"""Wire format for the detector outbox. Normalization precedes hashing."""

import os
import re
from datetime import datetime, timezone, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, BeforeValidator, AfterValidator, model_validator

MAX_SKEW = timedelta(seconds=int(os.getenv("DETECTION_MAX_FUTURE_SECONDS", "300")))
Id = Annotated[int, Field(strict=True, gt=0, le=2147483647)]
Count = Annotated[int, Field(strict=True, ge=0, le=2147483647)]
Code = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")]
Name = Annotated[str, Field(min_length=1, max_length=128)]
Variant = Literal["raw", "annotated", "labels"]
Timings = Annotated[
    dict[
        Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")], Annotated[float, Field(strict=True, ge=0)]
    ],
    Field(max_length=128),
]


class DetectorValidationError(ValueError):
    """Fixed diagnostic safe for server logs. Never include request values."""


def timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value, re.ASCII
    ):
        raise DetectorValidationError("RFC3339 timestamp required")
    # Python 3.10 requires an explicit UTC offset and 3 or 6 fractional digits.
    normalized = value.upper()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    normalized = re.sub(r"\.(\d+)", lambda match: "." + match[1][:6].ljust(6, "0"), normalized)
    try:
        dt = datetime.fromisoformat(normalized).astimezone(timezone.utc)
    except OverflowError as exc:
        raise DetectorValidationError("Invalid timestamp") from exc
    if dt > datetime.now(timezone.utc) + MAX_SKEW:
        raise DetectorValidationError("Timestamp too far in future")
    return dt


def safe_message(value):
    if not value.strip() or re.search(
        r"(?i)://|traceback|bearer\s|(?:password|secret|token|api[_-]?key|signature)\s*[:=]|[\r\n]", value
    ):
        raise DetectorValidationError("Expected a safe error description")
    return value


Timestamp = Annotated[datetime, BeforeValidator(timestamp)]
Message = Annotated[str, Field(min_length=1, max_length=1024), AfterValidator(safe_message)]


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Failure(Wire):
    error_code: Code
    error_message: Message


class ZoneError(Failure):
    zone_id: Id


class ZoneResult(Wire):
    zone_id: Id
    occupied: Count
    confidence: float = Field(strict=True, ge=0, le=1)


class Attempt(Wire):
    attempt_id: str = Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")
    camera_id: Id
    detector_id: Name
    config_version: str = Field(pattern=r"^[a-f0-9]{64}$")
    model_version: Name | None = None
    status: Literal["success", "partial", "failed"]
    error_code: Code | None
    error_message: Message | None
    started_at: Timestamp
    finished_at: Timestamp
    captured_at: Timestamp | None
    detected_cars_count: Count | None
    zones: list[ZoneResult] = Field(max_length=128)
    zone_errors: list[ZoneError] = Field(default_factory=list, max_length=128)
    snapshots_status: Literal["pending", "not_available"]
    timings_ms: Timings

    @model_validator(mode="after")
    def consistent(self):
        if self.finished_at < self.started_at or (
            self.captured_at and not self.started_at <= self.captured_at <= self.finished_at
        ):
            raise DetectorValidationError("Invalid capture interval")
        for group in (self.zones, self.zone_errors):
            group.sort(key=lambda z: z.zone_id)
        ids = [z.zone_id for z in self.zones + self.zone_errors]
        if len(set(ids)) != len(ids) or len(ids) > 128:
            raise DetectorValidationError("Invalid zone IDs")
        if (self.snapshots_status == "pending") != bool(self.zones):
            raise DetectorValidationError("Invalid snapshot state")
        success = self.status == "success"
        if (
            (self.error_code is None) != success
            or (self.error_message is None) != success
            or (success and self.zone_errors)
        ):
            raise DetectorValidationError("Invalid error fields")
        if self.status == "failed":
            if self.zones or self.detected_cars_count is not None:
                raise DetectorValidationError("Failed attempt has results")
        else:
            if self.captured_at is None:
                raise DetectorValidationError("captured_at is required for results")
            if self.detected_cars_count is None:
                raise DetectorValidationError("detected_cars_count is required for results")
            if self.detected_cars_count < sum(z.occupied for z in self.zones):
                raise DetectorValidationError("detected_cars_count is less than sum of zones.occupied")
            if "detection_total" not in self.timings_ms:
                raise DetectorValidationError("timings_ms.detection_total is required for results")
        if self.status == "partial":
            if (
                not self.zones
                or not self.zone_errors
                or (self.error_code, self.error_message)
                != (self.zone_errors[0].error_code, self.zone_errors[0].error_message)
            ):
                raise DetectorValidationError("Invalid partial result")
        return self


class Artifact(Wire):
    bucket: str = Field(min_length=1, max_length=255)
    object_key: str = Field(min_length=1, max_length=1024)
    url: str = Field(min_length=1, max_length=4096)
    variant: Variant
    captured_at: Timestamp
    content_type: Literal["image/jpeg", "text/plain; charset=utf-8"]


class UploadMetadata(Wire):
    snapshots: dict[Variant, Artifact]


class Upload(Wire):
    snapshots_status: Literal["uploaded", "partial", "failed"]
    snapshots_error_code: Code | None
    snapshots_error_message: Message | None
    metadata: UploadMetadata
    artifact_errors: dict[Variant, Failure]
    timings_ms: Timings

    @model_validator(mode="after")
    def consistent(self):
        files = self.metadata.snapshots
        complete = len(files) == 3
        expected = "uploaded" if complete else "partial" if files else "failed"
        if (
            self.snapshots_status != expected
            or (self.snapshots_error_code is None) != complete
            or (self.snapshots_error_message is None) != complete
        ):
            raise DetectorValidationError("Invalid upload state")
        if (files or self.artifact_errors) and self.artifact_errors.keys() != (
            {"raw", "annotated", "labels"} - files.keys()
        ):
            raise DetectorValidationError("Missing or duplicate variants")
        if (
            len({f.object_key for f in files.values()}) != len(files)
            or len({f.captured_at for f in files.values()}) > 1
        ):
            raise DetectorValidationError("Inconsistent artifacts")
        for variant, f in files.items():
            if (
                f.variant != variant
                or (variant == "labels") != (f.content_type.startswith("text/"))
                or len(f.object_key.encode()) > 1024
            ):
                raise DetectorValidationError("Invalid variant")
        return self


class Receipt(BaseModel):
    detection_run_id: Id
