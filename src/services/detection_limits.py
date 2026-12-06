import os
from dataclasses import dataclass


@dataclass(frozen=True)
class DetectionLimits:
    lists_per_user: int
    items_per_list: int
    pending_exports_per_user: int
    export_max_bytes: int
    export_ttl_seconds: int

    @classmethod
    def from_environment(cls):
        defaults = {
            "LISTS_PER_USER": 1000,
            "ITEMS_PER_LIST": 10000,
            "PENDING_EXPORTS_PER_USER": 2,
            "EXPORT_MAX_BYTES": 5 * 1024**3,
            "EXPORT_TTL_SECONDS": 24 * 60 * 60,
        }
        values = {}
        for name, default in defaults.items():
            variable = f"DETECTION_{name}"
            try:
                value = int(os.getenv(variable, str(default)))
                if value <= 0:
                    raise ValueError
            except ValueError as exc:
                raise ValueError(f"{variable} must be a positive integer") from exc
            values[name.lower()] = value
        return cls(**values)
