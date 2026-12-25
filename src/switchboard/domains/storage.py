"""Storage reads for agents and dashboards, all behind ops:read."""

from ..memory_subjects import MemorySubject
from ..schema import obj, string
from .common import array, output

NUM = {"type": "number", "minimum": 0}
NULL_NUM = {"type": ["number", "null"], "minimum": 0}
NULL_TEXT = {"type": ["string", "null"], "maxLength": 120}
LABEL = {**string(40), "pattern": "^disk-[a-f0-9]{20}$"}
TREND = obj(
    {
        "bytes_per_day": {"type": ["number", "null"]},
        "days_to_full": NULL_NUM,
        "samples": {"type": "integer", "minimum": 0},
    },
    ("bytes_per_day", "days_to_full", "samples"),
)
SMART = obj(
    {
        "model": {"type": ["string", "null"], "maxLength": 120},
        "enabled": {"type": ["boolean", "null"]},
        "passed": {"type": ["boolean", "null"]},
        "state": {"type": "string", "enum": ["ok", "standby", "unsupported", "disabled"]},
        **{
            key: NULL_NUM
            for key in (
                "temperature_c",
                "power_on_hours",
                "reallocated",
                "pending",
                "uncorrectable",
                "crc_errors",
                "percentage_used",
                "media_errors",
                "available_spare",
            )
        },
        "warnings": {**array(string(200)), "maxItems": 20},
        "notes": {**array(string(200)), "maxItems": 20},
        "sampled_at": NUM,
    }
)
SMART["required"] = list(SMART["properties"])
DISK = obj(
    {
        "id": string(10),
        "health_id": string(40),
        "model": {"type": "string", "maxLength": 120},
        "capacity_bytes": NUM,
        "internal": {"type": "boolean"},
        "protocol": {"type": "string", "maxLength": 40},
        "smart": SMART,
    },
    ("id", "health_id", "model", "capacity_bytes", "internal", "protocol", "smart"),
)
VOLUME = obj(
    {
        "id": string(1024),
        "label": LABEL,
        "name": string(120),
        "mount": string(1024),
        "fs": string(40),
        "role": NULL_TEXT,
        "physical_disk": NULL_TEXT,
        "container_id": NULL_TEXT,
        "total_bytes": NUM,
        "used_bytes": NUM,
        "free_bytes": NUM,
        "purgeable_bytes": NUM,
        "used_percent": {**NUM, "maximum": 100},
        "shares_space_with": {**array(string(1024)), "maxItems": 128},
    }
)
VOLUME["required"] = list(VOLUME["properties"])
VOLUME["properties"]["trash_bytes"] = NULL_NUM
CONTAINER = obj({**VOLUME["properties"], "trend": TREND}, [*VOLUME["required"], "trend"])
ALERT = obj(
    {"name": string(80), "status": string(20), "down_since": NUM, "alerted": {"type": "boolean"}},
    ("name", "status", "down_since", "alerted"),
)
STATUS = output(
    host=string(40),
    sampled_at=NUM,
    disks={**array(DISK), "maxItems": 64},
    containers={**array(CONTAINER), "maxItems": 128},
    volumes={**array(VOLUME), "maxItems": 128},
    alerts={**array(ALERT), "maxItems": 192},
)
STATUS["required"] += ["host", "sampled_at", "disks", "containers", "volumes", "alerts"]


def register(registry):
    @registry.declare(
        "storage_status",
        "Disk space, trends and drive health",
        "Disk space, fill trends and SMART drive health for the Mac and remote hosts. "
        "Use when checking disk space, fill trends or SMART health. Requires ops:read "
        "and enabled storage config. Returns disks, APFS usage, volumes, trends and alerts "
        "from the last sample under an hour old. External-volume trends exclude measured "
        "Trash; refresh forces a live, standby-safe read.",
        obj(
            {
                "host": {**string(40), "pattern": "^[a-z0-9_-]{1,40}$"},
                "refresh": {"type": "boolean"},
            }
        ),
        scope="ops:read",
        tier="read",
        timeout_s=180,
        idempotent=True,
        service="storage",
        output_schema=STATUS,
        memory=MemorySubject(
            "storage",
            arg_keys=("host",),
            result_paths=(
                "disks[].name",
                "disks[].id",
                "disks[].label",
                "disks[].health_id",
                "disks[].mount",
                "volumes[].name",
                "volumes[].id",
                "volumes[].label",
                "volumes[].health_id",
                "volumes[].mount",
                "containers[].name",
                "containers[].id",
                "containers[].label",
                "containers[].health_id",
                "containers[].mount",
            ),
        ),
    )
    async def status(core, client, args):
        host = args.get("host", "mac")
        if args.get("refresh", False):
            return await core.disk_health.status(host, True)
        return await core.disk_health.recent_status(host)

    @registry.declare(
        "storage_history",
        "Hourly disk fill history",
        "Disk fill history: hourly used-space samples for one container or volume. "
        "Use when charting a disk container or volume's sampled usage. Requires ops:read. "
        "Supply its storage_status label and days (1–35, default 7). Returns at most "
        "840 hourly used_bytes points. APFS volumes share their container series; "
        "missing history returns not_found.",
        obj({"label": LABEL, "days": {"type": "integer", "minimum": 1, "maximum": 35}}, ("label",)),
        scope="ops:read",
        tier="read",
        timeout_s=10,
        idempotent=True,
        service="storage",
        output_schema=output(
            label=LABEL,
            days={"type": "integer"},
            points={
                **array(obj({"sampled_at": NUM, "used_bytes": NUM}, ("sampled_at", "used_bytes"))),
                "maxItems": 840,
            },
        ),
        memory=MemorySubject("storage", arg_keys=("label",), result_paths=("label",)),
    )
    async def history(core, client, args):
        return core.disk_health.history(args["label"], args.get("days", 7))

    @registry.declare(
        "storage_breakdown",
        "Biggest folders and files",
        "Disk space breakdown by allocated folder and file size. Use when a drive is full, "
        "before deleting anything. Requires ops:diagnose, enabled storage and a storage_status "
        "label. Returns a cancellable job or one-hour cached scan, with largest folders/files, "
        "usage, skipped protected paths and partial/error counts. APFS clones and hard links "
        "can be counted more than once.",
        obj(
            {
                "label": LABEL,
                "depth": {"type": "integer", "minimum": 1, "maximum": 3},
                "limit": {"type": "integer", "minimum": 5, "maximum": 30},
                "refresh": {"type": "boolean"},
            },
            ("label",),
        ),
        scope="ops:diagnose",
        tier="read",
        timeout_s=10,
        idempotent=True,
        service="storage",
        max_result_chars=100000,
        output_schema=output(
            job_id=string(128),
            label=LABEL,
            folders={
                **array(
                    obj(
                        {
                            "path": string(4096),
                            "root": string(4096),
                            "depth": NUM,
                            "allocated_bytes": NUM,
                        },
                        ("path", "root", "depth", "allocated_bytes"),
                    )
                ),
                "maxItems": 90,
            },
            files={
                **array(
                    obj(
                        {
                            "path": string(4096),
                            "root": string(4096),
                            "depth": NUM,
                            "allocated_bytes": NUM,
                        },
                        ("path", "root", "depth", "allocated_bytes"),
                    )
                ),
                "maxItems": 30,
            },
            scanned_bytes=NUM,
            used_bytes=NUM,
            free_bytes=NUM,
            sampled_at=NUM,
            volume_sampled_at=NUM,
            partial={"type": "boolean"},
            reason=NULL_TEXT,
            errors={"type": "integer", "minimum": 0},
            not_scanned=array(string(4096)),
        ),
        memory=MemorySubject("storage", arg_keys=("label",), result_paths=("label",)),
    )
    async def breakdown(core, client, args):
        return await core.storage_breakdown.request(client, args)
