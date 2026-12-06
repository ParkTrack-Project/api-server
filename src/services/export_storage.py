"""Stream ZIPs into a private S3 bucket using server-side AES-256 encryption."""

import os
from functools import lru_cache
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

PART_SIZE = 8 * 1024**2


class ArchiveStorageError(Exception):
    pass


class MultipartArchive:
    def __init__(self, client, bucket: str, key: str):
        self.client = client
        self.target = {"Bucket": bucket, "Key": key}
        self.upload_id = client.create_multipart_upload(
            **self.target, ContentType="application/zip", ServerSideEncryption="AES256",
        )["UploadId"]
        self.parts = []
        self.buffer = bytearray()
        self.size = 0

    def write(self, data: bytes) -> int:
        pending = memoryview(data)
        while pending:
            take = min(len(pending), PART_SIZE - len(self.buffer))
            self.buffer.extend(pending[:take])
            pending = pending[take:]
            if len(self.buffer) == PART_SIZE:
                self._upload_part()
        self.size += len(data)
        return len(data)

    def flush(self):
        # ZipFile calls this before the caller commits the multipart object.
        pass

    def _upload_part(self):
        part_number = len(self.parts) + 1
        part = self.client.upload_part(
            **self.target, UploadId=self.upload_id, PartNumber=part_number, Body=bytes(self.buffer),
        )
        self.parts.append({"ETag": part["ETag"], "PartNumber": part_number})
        self.buffer.clear()

    def complete(self):
        if self.buffer:
            self._upload_part()
        self.client.complete_multipart_upload(
            **self.target, UploadId=self.upload_id, MultipartUpload={"Parts": self.parts},
        )


class ArchiveStorage:
    def __init__(self, client, bucket: str, prefix: str):
        self.client = client
        self.bucket = bucket
        self.prefix = prefix

    def new_key(self) -> str:
        return f"{self.prefix}/{uuid4().hex}.zip"

    def begin(self, key: str) -> MultipartArchive:
        return MultipartArchive(self.client, self.bucket, key)

    def open(self, key: str):
        try:
            return self.client.get_object(Bucket=self.bucket, Key=key)["Body"]
        except (BotoCoreError, ClientError, KeyError) as exc:
            raise ArchiveStorageError("Archive storage is unavailable") from exc

    def delete(self, key: str):
        # The key is committed to PostgreSQL before initiating the S3 upload.
        # This also finds an upload if the process died before receiving its ID.
        paginator = self.client.get_paginator("list_multipart_uploads")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=key):
            for upload in page.get("Uploads", ()):
                if upload["Key"] == key:
                    self.client.abort_multipart_upload(Bucket=self.bucket, Key=key, UploadId=upload["UploadId"])
        self.client.delete_object(Bucket=self.bucket, Key=key)


@lru_cache(maxsize=1)
def archive_storage() -> ArchiveStorage:
    bucket = os.getenv("DETECTION_EXPORT_S3_BUCKET", "").strip()
    prefix = os.getenv("DETECTION_EXPORT_S3_PREFIX", "detection-exports").strip("/")
    if not bucket or not prefix:
        raise ArchiveStorageError("Archive storage is not configured")
    try:
        client = boto3.client(
            "s3", endpoint_url=os.getenv("DETECTION_EXPORT_S3_ENDPOINT_URL") or os.getenv("SNAPSHOT_S3_ENDPOINT_URL"),
            region_name=os.getenv("DETECTION_EXPORT_S3_REGION") or os.getenv("SNAPSHOT_S3_REGION"),
            config=Config(connect_timeout=5, read_timeout=30, retries={"total_max_attempts": 3, "mode": "standard"}),
        )
    except (BotoCoreError, ValueError) as exc:
        raise ArchiveStorageError("Archive storage is unavailable") from exc
    return ArchiveStorage(client, bucket, prefix)
