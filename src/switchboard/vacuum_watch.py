"""Robot vacuum watcher: mirrors the vacuum into a HomeRelay State and raises home notices.

Polls the `roborock` bridge. While the vacuum is out working, the State named in
`backends.roborock.running_state` (an occupancy sensor, default "vacuum-running") is on, so
routines and Apple Home automations can react to it. Errors (stuck, dock faults, an empty
water tank) become home notifications; a finished run goes to the daily digest; worn brushes
and filters are mentioned at most once a week each. Nothing here moves the robot.
"""

import asyncio
import contextlib
import logging
import time

from .errors import CapabilityError

log = logging.getLogger(__name__)

POLL_S = 20
WEAR_CHECK_S = 6 * 3600
WEAR_PERCENT = 10
WEEK_S = 7 * 86400
PART_NAMES = {
    "main_brush": "main brush",
    "side_brush": "side brush",
    "filter": "filter",
    "sensors": "sensors (need a wipe)",
}


def words(code):
    return str(code).replace("_", " ").strip().capitalize()


class VacuumWatch:
    def __init__(self, core, clock=time.time):
        self.core = core
        self.clock = clock
        self.task = None
        self.seq = None
        self.running = None
        self.status = None
        self.wear_checked = 0.0

    @property
    def settings(self):
        return self.core.config.backends.get("roborock", {})

    def enabled(self):
        return bool(self.settings.get("enabled", False))

    async def start(self):
        if self.enabled() and self.task is None:
            self.task = asyncio.create_task(self.loop())

    async def close(self):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
            self.task = None

    async def loop(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except CapabilityError as exc:
                log.debug("vacuum watch: %s", exc.code)
            except Exception as exc:  # noqa: BLE001 - keep watching; never log payloads
                log.warning("vacuum watch failed (%s)", type(exc).__name__)
            await asyncio.sleep(POLL_S)

    async def tick(self):
        status = await self.core.backends.get("roborock", "/status")
        if isinstance(status, dict):
            current = {key: value for key, value in status.items() if key != "updated_at"}
            if current != self.status:
                self.status = current
                self.core.changes.bump("vacuum")
        if isinstance(status, dict) and isinstance(status.get("active"), bool):
            await self.mirror(status["active"])
        await self.read_events()
        if self.clock() - self.wear_checked >= WEAR_CHECK_S:
            self.wear_checked = self.clock()
            await self.check_wear()

    async def mirror(self, active):
        if active == self.running:
            return
        state = self.settings.get("running_state", "vacuum-running")
        await self.core.backends.request(
            "home", "/states/" + state, payload={"on": active}, method="PUT"
        )
        self.running = active

    async def read_events(self):
        since = self.seq if self.seq is not None else 0
        data = await self.core.backends.get("roborock", "/events", params={"since": str(since)})
        if not isinstance(data, dict) or not isinstance(data.get("seq"), int):
            return
        first = self.seq is None or data["seq"] < since  # start-up or bridge restart
        self.seq = data["seq"]
        if first:
            return  # don't replay what happened before we were watching
        for event in data.get("events") or []:
            if isinstance(event, dict):
                self.notice(event)

    def notice(self, event):
        kind, seq = event.get("kind"), event.get("seq")
        key = f"vacuum:{seq}:{kind}"
        if kind == "error":
            self.notify(
                key,
                "Vacuum needs help",
                f"{words(event.get('code'))}. It has stopped where it is.",
                tier="normal",
                group="vacuum:error",
            )
        elif kind == "dock_error":
            self.notify(
                key,
                "Vacuum dock needs attention",
                f"{words(event.get('code'))}.",
                tier="normal",
                group="vacuum:dock",
            )
        elif kind == "water_low":
            self.notify(
                key,
                "Vacuum water tank",
                "The clean water tank is empty or the dirty one is full.",
                tier="normal",
                group="vacuum:water",
                cooldown=3600,
            )
        elif kind == "run_finished":
            area, minutes = event.get("area_m2"), event.get("minutes")
            detail = (
                f"Cleaned {area} m² in {minutes} min."
                if area is not None and minutes is not None
                else "Back on the dock."
            )
            self.notify(key, "Vacuum finished", detail, tier="digest", group="vacuum:run")

    async def check_wear(self):
        data = await self.core.backends.get("roborock", "/consumables")
        for part in (data or {}).get("consumables") or []:
            if not isinstance(part, dict) or part.get("name") not in PART_NAMES:
                continue
            left = part.get("left_percent")
            if isinstance(left, int) and left <= WEAR_PERCENT:
                name = PART_NAMES[part["name"]]
                self.notify(
                    f"vacuum:wear:{part['name']}:{int(self.clock() // WEEK_S)}",
                    "Vacuum maintenance",
                    f"The {name} is at {left}% of its life; time to clean or replace it.",
                    tier="digest",
                    group=f"vacuum:wear:{part['name']}",
                    cooldown=WEEK_S,
                )

    def notify(self, key, title, body, **kwargs):
        engine = self.core.routines
        if engine is None:
            return
        engine.notify(key, title, body, **kwargs)
