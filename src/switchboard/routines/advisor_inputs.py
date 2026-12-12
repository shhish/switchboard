"""Read-only HomeRelay and NWS inputs shared by the home advisors."""

import asyncio
import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path

from ..errors import CapabilityError
from .evaluate import REPORT_ORIGINS
from .model import finite

ADVICE_ID_OFFSET = 2**60
OBSERVED = {"report", "readback", "write"}


def reported_at(row):
    if row.get("origin") == "sample" or row.get("provenance") not in OBSERVED:
        return None
    return timestamp(row.get("reported_at"))


class DeviceReports:
    """Observations are independent of cached index values and journal timestamps."""

    def __init__(self):
        self.values = {}
        self.trusted = {}
        self.reachable_since = {}

    def clear(self):
        self.values.clear()
        self.trusted.clear()
        self.reachable_since.clear()

    def reachability(self, aid, reachable, at):
        if reachable is True:
            self.reachable_since.setdefault(aid, at)
        else:
            self.reachable_since.pop(aid, None)

    def save(self, cid, row, received=None):
        at = reported_at(row)
        if at is not None and (cid not in self.trusted or at >= self.trusted[cid][0]):
            self.trusted[cid] = (at, row.get("value"))
        if at is None and "provenance" not in row and "reported_at" not in row:
            if row.get("origin") == "notification":
                at = received
        if at is not None and (cid not in self.values or at >= self.values[cid][0]):
            self.values[cid] = (at, row.get("value"))

    def snapshot(self, rows, at=None):
        for accessory in rows:
            if not isinstance(accessory, dict):
                continue
            if at is not None and (aid := accessory.get("id")):
                self.reachability(aid, accessory.get("reachable"), at)
            for service in accessory.get("services") or ():
                for char in service.get("characteristics") or ():
                    if char.get("type") in ("lockState", "currentTemperature") and char.get("id"):
                        self.save(char["id"], char)

    def reading(self, cid, start, end, points=(), *, trusted_only=False):
        reports = [
            (at, point.get("value"))
            for point in points
            if (at := reported_at(point)) is not None and start <= at <= end
        ]
        live = (self.trusted if trusted_only else self.values).get(cid)
        if live and start <= live[0] <= end:
            reports.append(live)
        return max(reports, key=lambda row: row[0], default=None)


class AdvisorDatabase:
    def __init__(self, db):
        host = Path(db.execute("PRAGMA database_list").fetchone()["file"])
        self.host_uri = host.as_uri() + "?mode=ro"
        self.path = host.with_name("home-advisors.sqlite3")
        self.schema = []
        self.ready = False
        self.init_lock = threading.Lock()

    async def run(self, operation, *args, **kwargs):
        def connect():
            db = sqlite3.connect(self.path, timeout=0.25, uri=True)
            db.row_factory = sqlite3.Row
            return db

        def execute():
            with self.init_lock:
                if not self.ready:
                    fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                    os.close(fd)
                    with closing(connect()) as db:
                        db.executescript("PRAGMA main.journal_mode=WAL;\n" + "\n".join(self.schema))
                        db.execute("ATTACH DATABASE ? AS house", (self.host_uri,))
                        self.migrate(db)
                    self.ready = True
            with closing(connect()) as db:
                db.execute("ATTACH DATABASE ? AS house", (self.host_uri,))
                return operation(db, *args, **kwargs)

        return await asyncio.to_thread(execute)

    @staticmethod
    def migrate(db):
        tables = {
            row[0] for row in db.execute("SELECT name FROM house.sqlite_master WHERE type='table'")
        }
        with db:
            if db.execute("INSERT OR IGNORE INTO advisor_meta VALUES ('legacy-import')").rowcount:
                for table in ("home_dog_walks", "home_digest_walks"):
                    if table in tables:
                        db.execute(
                            f"INSERT OR IGNORE INTO main.{table} SELECT * FROM house.{table}"
                        )


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.timestamp() if parsed.utcoffset() is not None else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


async def weather_read(engine, kind, args):
    try:
        result = await engine.core.backends.weather.read(kind, args)
    except CapabilityError:
        return {}
    return result if result.get("status") == "ok" and result.get("stale") is False else {}


async def forecast(engine):
    result = await weather_read(engine, "hourly", {"hours": 12})
    periods = []
    for row in result.get("hours", ()):
        start = timestamp(row.get("hour"))
        if start is not None:
            periods.append((start, row.get("temp_f"), row.get("precip_percent")))
    return sorted(periods, key=lambda row: row[0])


def rain_hours(periods, now, horizon):
    for start, _, chance in periods:
        if start + 3600 > now and start <= now + horizon and finite(chance) and chance >= 60:
            yield start


class HomeHistory:
    def __init__(self, engine):
        self.engine = engine

    async def raw(self, ids, start, end):
        """Return mapped raw reports and outage ranges, or None for incomplete history."""
        if not ids or int(start * 1000) >= int(end * 1000):
            return None
        try:
            response = await self.engine.core.backends.get(
                "home",
                "/history",
                params={
                    "series": ",".join(ids),
                    "from": str(int(start * 1000)),
                    "to": str(int(end * 1000)),
                    "step": "raw",
                },
            )
        except CapabilityError:
            return None
        if not isinstance(response, dict) or not isinstance(response.get("series"), list):
            return None
        rows = {}
        for series in response["series"]:
            if not isinstance(series, dict) or series.get("truncated"):
                return None
            identity, points = series.get("series"), series.get("points")
            if (
                not isinstance(identity, dict)
                or not isinstance(identity.get("characteristicId"), str)
                or not isinstance(points, list)
                or any(not isinstance(p, dict) or type(p.get("t")) is not int for p in points)
            ):
                return None
            rows[identity["characteristicId"]] = points
        if rows.keys() != set(ids):
            return None
        gaps = []
        for gap in response.get("gaps", ()):
            if not isinstance(gap, list) or len(gap) != 2 or not all(finite(t) for t in gap):
                return None
            gaps.append((gap[0] / 1000, gap[1] / 1000))
        for cid, points in rows.items():
            self.engine.index.record_archive(
                cid, (point["t"] for point in points if point.get("origin") in REPORT_ORIGINS)
            )
        return rows, gaps
