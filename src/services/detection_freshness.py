import os
from datetime import datetime, timedelta, timezone


_THRESHOLD_ENV = "DETECTION_DATA_FRESHNESS_THRESHOLD"
try:
    _threshold_seconds = int(os.getenv(_THRESHOLD_ENV, "300"))
    _freshness_window = timedelta(seconds=_threshold_seconds)
    if _threshold_seconds < 0:
        raise ValueError
except (ValueError, OverflowError) as exc:
    raise ValueError(f"{_THRESHOLD_ENV} must be a non-negative number of seconds") from exc


def detection_freshness_cutoff(reference_time: datetime) -> datetime:
    return reference_time.astimezone(timezone.utc) - _freshness_window
