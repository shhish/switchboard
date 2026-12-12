"""Periodic window advice using fresh indoor reports and NWS forecasts."""

import asyncio
from datetime import datetime, timedelta

from .advisor_inputs import forecast, rain_hours, timestamp, weather_read
from .evaluate import Unresolved
from .house import iso
from .model import finite, wall_time

DWELL = 30 * 60
SAMPLE_EVERY = 60
MAX_SAMPLE_GAP = 2 * SAMPLE_EVERY
INDOOR_MAX_AGE = 65 * 60
OUTDOOR_MAX_AGE = 60 * 60
OPEN_GROUP = "window_open"
CLOSE_GROUP = "window_close"


def cool_until(hours, now, indoor):
    """End of the contiguous forecast span that's cooler than the room."""
    until = now
    for start, temp_f, _ in hours:
        end = start + 3600
        if end <= until:
            continue
        if start > until or not finite(temp_f) or (temp_f - 32) * 5 / 9 >= indoor:
            break
        until = end
    return until


class WindowAdvisor:
    def __init__(self, engine, history):
        self.engine, self.history = engine, history
        self.next_tick = 0
        self.cool_since = None
        self.last_sample = None
        self.sample_ids = ()
        self.state = "waiting"

    @property
    def settings(self):
        return self.engine.house.model.get("advisors", {}).get("window", {})

    @property
    def allowed(self):
        return self.settings.get("enabled", False) and self.engine.house.value("house_mode") in (
            "Home",
            "Sleep",
        )

    def sensors(self):
        index = self.engine.index
        if selectors := self.settings.get("sensors"):
            try:
                selected = [index.accessories_for(sel) for sel in selectors]
            except Unresolved:
                return {}
            if any(len(aids) != 1 for aids in selected):
                return {}
            aids = {aids[0] for aids in selected}
        else:
            aids = {
                c["accessory_id"]
                for c in index.chars.values()
                if c["type"] == "currentTemperature"
                and (
                    c["service_type"] == "thermostat"
                    or "ecobee" in index.accessories[c["accessory_id"]]["name"].casefold()
                )
            }
        result = {}
        for aid in sorted(aids):
            accessory = index.accessories[aid]
            if accessory["reachable"] is not True or not accessory["reachability_known"]:
                return {}
            ids = [
                cid
                for cid in accessory["char_ids"]
                if index.chars[cid]["type"] == "currentTemperature" and index.chars[cid]["readable"]
            ]
            if len(ids) != 1:
                return {}
            result[ids[0]] = accessory["room"] or accessory["name"]
        return result if len(result) <= 20 else {}

    async def indoor(self, now, sensors):
        reports = await self.history.raw(sensors, now - INDOOR_MAX_AGE, now + 0.001)
        rows, gaps = reports if reports is not None else ({}, ())
        readings = []
        for cid, room in sensors.items():
            char = self.engine.index.chars.get(cid)
            if char is None:
                return None
            since = max(
                now - INDOOR_MAX_AGE,
                (char.get("reachable_at") or 0) / 1000,
                max((end for _, end in gaps), default=0),
            )
            reading = self.engine.device_reports.reading(cid, since, now, rows.get(cid, ()))
            if reading is None or not finite(reading[1]):
                return None
            readings.append((reading[1], room))
        return max(readings, default=None)

    async def last_notice(self, group, day=None):
        return await self.engine.advisor_db.run(self.read_notice, group, day)

    @staticmethod
    def read_notice(db, group, day):
        if day is not None:
            return db.execute(
                "SELECT * FROM house.home_notifications WHERE source=?", (f"{group}:{day}",)
            ).fetchone()
        return db.execute(
            "SELECT * FROM house.home_notifications WHERE group_key=? ORDER BY at DESC,id DESC "
            "LIMIT 1",
            (group,),
        ).fetchone()

    async def describe(self):
        opened, closed = await asyncio.gather(
            self.last_notice(OPEN_GROUP), self.last_notice(CLOSE_GROUP)
        )
        return {
            "enabled": self.settings.get("enabled", False),
            "state": (
                "disabled"
                if not self.settings.get("enabled")
                else "mode_gated"
                if not self.allowed
                else self.state
            ),
            "cool_since": iso(self.cool_since) if self.allowed else None,
            "last_open": await self.public_notice(opened),
            "last_close": await self.public_notice(closed),
        }

    async def public_notice(self, row):
        if row is None:
            return None
        delivered, uncertain = await self.engine.advisor_db.run(self.read_delivery, row)
        return {key: row[key] for key in ("tier", "title", "message")} | {
            "state": "uncertain" if uncertain and delivered is None else row["state"],
            "at": iso(row["at"]),
            "delivered_at": iso(delivered),
            "uncertain": uncertain,
        }

    @staticmethod
    def read_delivery(db, notice):
        if notice["tier"] == "digest":
            # The digest and its contributing rows share the same queue timestamp.
            line = f"{notice['title']}: {' '.join(notice['message'].split())[:130]}".rstrip(": ")
            rows = db.execute(
                "SELECT delivered_at,last_error_code,json_extract(payload, '$.body') AS body "
                "FROM house.alert_outbox WHERE dedupe_key GLOB 'home-digest:*' AND created_at=?",
                (notice["digested_at"],),
            )
            rows = [row for row in rows if line in row["body"].splitlines()]
        else:
            rows = db.execute(
                "SELECT delivered_at,last_error_code FROM house.alert_outbox WHERE dedupe_key=?",
                (notice["source"],),
            ).fetchall()
        delivered = min(
            (r["delivered_at"] for r in rows if r["delivered_at"] is not None), default=None
        )
        return delivered, any(r["last_error_code"] == "uncertain" for r in rows)

    def reset(self, state):
        self.cool_since = None
        self.state = state

    def notify(self, group, day, message):
        if not self.allowed:
            return
        self.engine.notify(
            f"{group}:{day}",
            "Window advisor",
            message,
            tier="digest" if self.engine.house.value("house_mode") == "Sleep" else "normal",
            group=group,
            expires_at=wall_time(day + timedelta(days=1), "00:00", self.engine.zone),
        )

    async def temperatures(self, now):
        sensors = self.sensors()
        if not sensors:
            return None
        indoor, outdoor = await asyncio.gather(
            self.indoor(now, sensors), weather_read(self.engine, "now", {})
        )
        observed = timestamp(outdoor.get("observed_at"))
        temp = outdoor.get("temp_c")
        if (
            not self.allowed
            or not self.engine.connected
            or self.sensors() != sensors
            or indoor is None
            or not finite(temp)
            or observed is None
            or not now - OUTDOOR_MAX_AGE <= observed <= now
        ):
            return None
        room_temp, room = indoor
        return room_temp, room, room_temp - temp, tuple(sensors)

    async def close_dwell_met(self, now, opened=None):
        day = datetime.fromtimestamp(now, self.engine.zone).date()
        opened = opened if opened is not None else await self.last_notice(OPEN_GROUP, day)
        if opened is None:
            return False
        delivered, _ = await self.engine.advisor_db.run(self.read_delivery, opened)
        return delivered is not None and now - delivered >= DWELL

    async def tick(self):
        now = self.engine.clock()
        if not self.allowed or not (self.engine.connected and self.engine.index_ready):
            self.reset("mode_gated" if not self.allowed else "waiting_for_readings")
            return
        if now < self.next_tick:
            return
        self.next_tick = now + SAMPLE_EVERY
        day = datetime.fromtimestamp(now, self.engine.zone).date()
        opened, closed = await asyncio.gather(
            self.last_notice(OPEN_GROUP, day), self.last_notice(CLOSE_GROUP, day)
        )
        if closed is not None:
            self.reset("close_advised")
            return
        if opened is not None:
            if not await self.close_dwell_met(now, opened):
                self.reset("open_advised")
                return
            hours = await forecast(self.engine)
            if next(rain_hours(hours, now, 75 * 60), None) is not None:
                self.notify(CLOSE_GROUP, day, "Rain in about an hour, close the windows?")
                self.reset("close_advised")
                return
        readings = await self.temperatures(now)
        if readings is None:
            self.reset("waiting_for_readings")
            return
        room_temp, room, delta, sensor_ids = readings
        if opened:
            # The warm threshold is 1 °C above parity to ignore small reversals.
            if delta > -1:
                self.reset("open_advised")
                return
            self.notify(CLOSE_GROUP, day, "It's warmer outside now")
            self.reset("close_advised")
            return

        if delta < 3 or room_temp <= 24:
            self.reset("waiting_for_cooling")
            return
        if (
            self.cool_since is None
            or self.last_sample is None
            or now - self.last_sample > MAX_SAMPLE_GAP
            or self.sample_ids != sensor_ids
        ):
            self.cool_since = now
        self.last_sample, self.sample_ids = now, sensor_ids
        self.state = "cooling_dwell"
        if now - self.cool_since < DWELL:
            return

        hours = await forecast(self.engine)
        if not self.allowed or not self.engine.connected:
            self.reset("mode_gated")
            return
        until = cool_until(hours, now, room_temp)
        if until < now + 2 * 3600:
            self.state = "waiting_for_forecast"
            return
        label = datetime.fromtimestamp(until, self.engine.zone).strftime("%H:%M")
        self.notify(
            OPEN_GROUP,
            day,
            f"It's {delta:.0f} °C cooler outside than the {room.lower()} until about {label}. "
            "Open a window?",
        )
        self.reset("open_advised")
