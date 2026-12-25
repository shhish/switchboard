"""Opt-in storage sampling and closed, finite alert thresholds."""

DEFAULT_STORAGE = {
    "enabled": False,
    "breakdown": {"roots": {}},
    "warn_percent": 90,
    "critical_percent": 95,
    "warn_days_to_full": 14,
    "hysteresis_percent": 2,
    # Optional free-space floors (GB, 0 = off). When set, a container past the
    # percentage threshold alerts only while free space is also below the floor:
    # 90% of a 14 TB media disk still leaves 1.4 TB.
    "warn_free_gb": 0,
    "critical_free_gb": 0,
    "temperature_c": 55,
    "nvme_percentage_used": 90,
}


def storage_settings(value):
    if not isinstance(value, dict) or set(value) - DEFAULT_STORAGE.keys():
        raise ValueError("Invalid storage fields")
    result = {**DEFAULT_STORAGE, **value}
    if type(result["enabled"]) is not bool:
        raise ValueError("Storage enabled must be boolean")
    for key, low, high in (
        ("warn_percent", 1, 100),
        ("critical_percent", 1, 100),
        ("warn_days_to_full", 1, 365),
        ("hysteresis_percent", 0, 20),
        ("warn_free_gb", 0, 1_000_000),
        ("critical_free_gb", 0, 1_000_000),
        ("temperature_c", 20, 100),
        ("nvme_percentage_used", 1, 100),
    ):
        if type(result[key]) not in (int, float) or not low <= result[key] <= high:
            raise ValueError("Invalid storage threshold")
    if not result["hysteresis_percent"] < result["warn_percent"] < result["critical_percent"]:
        raise ValueError("Storage thresholds must be ordered")
    if result["warn_free_gb"] and result["critical_free_gb"] >= result["warn_free_gb"]:
        raise ValueError("Storage thresholds must be ordered")
    import re
    from pathlib import Path

    breakdown = result["breakdown"]
    if not isinstance(breakdown, dict) or set(breakdown) - {"roots"}:
        raise ValueError("Invalid storage breakdown fields")
    roots = breakdown.get("roots", {})
    if not isinstance(roots, dict) or len(roots) > 128:
        raise ValueError("Invalid storage breakdown roots")
    for label, paths in roots.items():
        if not isinstance(label, str) or not re.fullmatch(r"disk-[a-f0-9]{20}", label):
            raise ValueError("Storage breakdown roots require a storage_status label")
        if (
            not isinstance(paths, list)
            or not 1 <= len(paths) <= 16
            or any(
                not isinstance(p, str)
                or not 1 <= len(p) <= 1024
                or not Path(p).expanduser().is_absolute()
                or ".." in Path(p).parts
                or any(ord(c) < 32 or ord(c) == 127 for c in p)
                for p in paths
            )
        ):
            raise ValueError("Storage breakdown roots must be absolute paths (up to 16)")
    result["breakdown"] = {"roots": dict(roots)}
    return result
