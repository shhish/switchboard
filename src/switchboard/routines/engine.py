"""Runs approved routines: listens to HomeRelay, fires triggers, executes steps.

One asyncio task follows HomeRelay's event stream from a saved position, so a
restart replays what it missed. A second task ticks every few seconds for
held-for timers and time and sun triggers. Each run is its own task; every
step is journaled before and after it runs, and goes through `Core.call` as
the routine's author, so policy, approvals and audit apply as for any agent.
"""

import asyncio
import contextlib
import json
import logging
import time
from collections import defaultdict, deque
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256

import aiohttp

from ..errors import CapabilityError
from ..execution import ROUTINE_CAUSE, ROUTINE_LOW_RISK, ROUTINE_WRITE, Execution, ulid
from .advisor_inputs import AdvisorDatabase, DeviceReports, HomeHistory
from .advisors import WindowAdvisor
from .dog_walks import DogWalks
from .evaluate import (
    Evaluator,
    HomeIndex,
    Unresolved,
    check_value,
    crossed,
    local_zone,
    same,
    word_value,
)
from .home_issues import HomeIssues
from .house import HouseState
from .journal import CONTROL_CLIENTS, HomeJournal, journal_guard
from .language import MAX_RUNTIME, SECURE_TARGETS, format_duration, routine_steps
from .learner import HomeLearner
from .model import EMPTY_MODEL, finite, normalize_value, wall_time
from .notifications import HomeNotifications
from .occupancy import Occupancy
from .replay import VacationReplay
from .scene_engine import SceneEngine
from .scene_model import current_scene, eligible, level
from .store import MODEL_RECORD, RoutineStore
from .templates import render
from .validator import reference_problem, selectors, state_id, value_references

log = logging.getLogger("switchboard.routines")

TICK_S = 5
STALE_EVENT_S = 600
STALE_BUTTON_MS = 30_000
COLOUR_ECHO_MS = 5_000
OWN_WRITE_MS = 60_000
COLOUR_SIDE_EFFECTS = {
    "colorTemperature": {"hue", "saturation"},
    "hue": {"colorTemperature"},
    "saturation": {"colorTemperature"},
}
MISFIRE_S = 600
MAX_DEPTH = 3
WRITES_PER_MINUTE = 20
BREAKER_FAILURES = 5
INITIAL_CLOUD_GRACE_S = 2
APPROVAL_POLL_S = 2
CLEANUP_WRITE_WAIT_S = 10
# Steps that are safe to run again after a crash interrupted them.
RESUMABLE = {
    "home.set",
    "home.scene",
    "state.set",
    "notify",
    "wait",
    "wait_until",
    "if",
    "repeat",
    "stop",
}


@dataclass(eq=False)
class EchoWrite:
    characteristic_id: str
    kind: str
    value: object
    cause: str
    at: int
    consumed: bool = False


class Stop(Exception):
    """Ends a run early without failing it."""

    def __init__(self, reason="stopped"):
        self.reason = reason


class StepFailed(Exception):
    def __init__(self, code, message, *, output=None):
        self.code = code
        self.output = output
        super().__init__(message)


class Break(Exception):
    pass


class RuntimeExceeded(Exception):
    pass


class Indeterminate(Exception):
    pass


def parse_ts(value):
    """HomeRelay's ISO 8601 timestamps to epoch ms (None if unparseable)."""
    if not isinstance(value, str):
        return None
    try:
        text = value.replace("Z", "+00:00")
        if len(text) > 5 and text[-5] in "+-" and text[-3] != ":":
            text = text[:-2] + ":" + text[-2:]
        return int(datetime.fromisoformat(text).timestamp() * 1000)
    except ValueError:
        return None


class RoutineEngine:
    def __init__(self, core, clock=time.time):
        self.core = core
        self.clock = clock
        self.store = RoutineStore(core.storage, clock)
        self.house = HouseState(
            core.storage, clock, Occupancy(self), lambda: core.changes.bump("home_variables")
        )
        self.house_index = HomeIndex(clock)
        self.house_snapshot_ready = False
        self.house_replay_before_ms = None
        self.house_overlap = None
        self.house_unreported = set(json.loads(self.store.meta("house_unreported", "[]")))
        self.index_refresh = asyncio.Lock()
        self.initial_snapshot = asyncio.Event()
        self.reconciling_start = False
        self.expiry_timer = None
        self.expiry_deadline = None
        self.cloud_task = None
        self.cloud_check_at = None
        self.model_active = False
        self.lifecycle = asyncio.Lock()
        self.activation = asyncio.Lock()
        self.approval_asks = asyncio.Lock()
        self.index = HomeIndex(clock)
        self.zone = local_zone()
        weather = getattr(core.config, "weather", None) or {}
        location = (
            (weather["lat"], weather["lon"])
            if weather.get("lat") is not None and weather.get("lon") is not None
            else None
        )

        async def tools(author, tool, args):
            return await self.core.call(author, tool, args, Execution.new("routine"))

        self.evaluator = Evaluator(
            self.index,
            location=location,
            zone=self.zone,
            history=self.history_summary,
            tools=tools,
            variables=self.variable_condition,
            clock=clock,
        )
        self.scenes = []
        self.versions = {}
        self.device_watch = defaultdict(list)
        self.held_watch = defaultdict(list)
        self.reach_watch = defaultdict(list)
        self.tasks = {}
        self.running = defaultdict(set)
        self.cancel_reasons = {}
        self.writes = defaultdict(deque)
        self.echo_writes = {}
        self.inflight_echo_writes = defaultdict(list)
        self.dynamic_locks = defaultdict(asyncio.Lock)
        self.cleaning = {}
        self.cleanup_writes = {}
        self.skips = {}
        self.changed = asyncio.Event()
        self.loops = []
        self.connected = False
        self.last_error = None
        self.index_ready = False
        self.pending_seq = None
        self.next_cache = {}
        self.journal = HomeJournal(self)
        self.advisor_db = AdvisorDatabase(self.store.db)
        self.device_reports = DeviceReports()
        history = HomeHistory(self)
        self.dog_walks = DogWalks(self, history)
        self.notifications = HomeNotifications(self)
        self.window_advisor = WindowAdvisor(self, history)
        self.issues = HomeIssues(self.store, lambda: self.clock(), self.journal)
        self.learner = HomeLearner(self)
        self.replay = VacationReplay(self)
        self.scene_engine = SceneEngine(self)
        self.learning_task = None
        self.advisor_task = None
        self.advisor_next = 0
        self.advisor_configuration = None
        self.weather_observation = None
        self.stream_store = self.store.meta("homerelay_store", "")

    # MARK: - Lifecycle

    async def start(self):
        if hasattr(self.core, "monitor"):
            self.core.monitor.on_event(self.on_service_event)
        self.load_versions()
        home = self.core.config.backends["home"]
        if self.versions or self.model_active or self.store.open_runs():
            await self.ensure_running()
        elif home.get("enabled", True) and home.get("token_file"):
            # Device health can monitor an empty installation without delaying Core.start.
            self.loops = [asyncio.create_task(self.follow()), asyncio.create_task(self.tick_loop())]

    async def wait_for_initial_snapshot(self):
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(10):
                await self.initial_snapshot.wait()

    async def ensure_running(self):
        async with self.lifecycle:
            if self.loops:
                await self.wait_for_initial_snapshot()
                return
            existing = self.store.open_runs()
            self.initial_snapshot.clear()
            self.reconciling_start = True
            self.loops = [asyncio.create_task(self.follow())]
            try:
                await self.wait_for_initial_snapshot()
                await self.update_house()
                self.resume_runs(existing)
            finally:
                self.reconciling_start = False
            self.publish_house(self.house.store.pending())
            self.loops.append(asyncio.create_task(self.tick_loop()))

    def save_position(self):
        if self.pending_seq is not None:
            self.store.set_meta("homerelay_seq", self.pending_seq)
            self.pending_seq = None

    def event_cursor(self):
        value = self.pending_seq or self.store.meta("homerelay_seq")
        return int(value) if value and value.isdigit() else None

    async def close(self):
        self.save_position()
        if self.expiry_timer:
            self.expiry_timer.cancel()
        self.expiry_timer = self.expiry_deadline = None
        tasks = [*self.loops, *self.tasks.values()]
        self.loops = []
        if self.cloud_task is not None:
            tasks.append(self.cloud_task)
        if self.scene_engine.task is not None:
            tasks.append(self.scene_engine.task)
            self.scene_engine.task = None
        if self.replay.task is not None:
            tasks.append(self.replay.task)
        if self.learning_task is not None:
            tasks.append(self.learning_task)
            self.learning_task = None
        if self.advisor_task is not None:
            tasks.append(self.advisor_task)
            self.advisor_task = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if pending := set(self.cleanup_writes.values()):
            _, pending = await asyncio.wait(pending, timeout=CLEANUP_WRITE_WAIT_S)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        self.loops = []
        self.tasks = {}
        self.connected = False

    def load_versions(self):
        active = self.store.active()
        model = next((v for v in active if v["routine"] == MODEL_RECORD), None)
        self.model_active = model is not None
        previous = self.versions
        self.versions = {
            v["routine"]: previous[v["routine"]] if v == previous.get(v["routine"]) else v
            for v in active
            if v["routine"] != MODEL_RECORD
        }
        self.house.load(model["definition"] if model else EMPTY_MODEL, self.house_index)
        self.scene_engine.load(model)
        self.replay.state_changed(model_hash=model["hash"] if model else None)
        with journal_guard("prune occupancy sessions"):
            self.journal.prune_presence()

    async def reload(self):
        """After an approval or a disable: pick up active versions and watches."""
        self.load_versions()
        for run in self.store.open_runs():
            if not self.current_run_version(run):
                reason = "superseded" if run["routine"] in self.versions else "disabled"
                if run["run_id"] in self.tasks:
                    self.cancel(run["run_id"], reason)
                elif run["status"] == "queued":
                    self.finish_run(run["run_id"], "cancelled", "routine no longer active")
        if self.versions or self.model_active:
            await self.ensure_running()
            self.rebuild()
            self.reconcile_held()
            await self.update_house()
            self.schedule_scenes()

    def status(self):
        return {
            "paused": self.paused(),
            "active": len(self.versions),
            "running": sum(len(v) for v in self.running.values()),
            "homerelay": "connected"
            if self.connected
            else ("idle" if not self.loops else "reconnecting"),
            "position": self.store.meta("homerelay_seq"),
            "last_error": self.last_error,
        }

    # MARK: - HomeRelay

    async def refresh_index(self):
        async with self.index_refresh:
            # /accessories carries no event-log watermark. The SSE reader is
            # already subscribed and buffers overlap from before the request.
            overlap = self.house_overlap = []
            fresh = not self.house_snapshot_ready
            self.house_snapshot_ready = False
            try:
                observed_ms = int(self.clock() * 1000)
                rows = await self.core.backends.get("home", "/accessories")
                try:
                    states = await self.core.backends.get("home", "/states")
                except CapabilityError:
                    states = []  # An older HomeRelay without States.
                if not isinstance(rows, list):
                    raise CapabilityError("backend_invalid", "home: invalid accessory listing")
                try:
                    rooms = await self.core.backends.get("home", "/rooms")
                except CapabilityError:
                    rooms = []
                self.index.load(
                    [*rows, *self.index.state_rows(states)],
                    rooms=rooms if isinstance(rooms, list) else (),
                    observed_ms=observed_ms,
                )
                self.echo_writes = {
                    aid: writes
                    for aid, writes in self.echo_writes.items()
                    if aid in self.index.accessories
                }
                self.device_reports.snapshot(rows, observed_ms / 1000 if self.connected else None)
                self.scene_engine.next_coverage = 0
                with journal_guard("reconcile device values"):
                    self.journal.reconcile_devices(self.stream_store)
                self.index_ready = True
                try:
                    self.scenes = await self.core.backends.home_scenes()
                except CapabilityError as exc:
                    self.scenes = []
                    self.last_error = exc.code
                if not self.connected:
                    return  # A snapshot alone cannot establish a continuous clear hold.
                self.house_index.accessories = deepcopy(self.index.accessories)
                self.house_index.chars = deepcopy(self.index.chars)
                unreachable = {
                    char["id"]
                    for char in self.house_index.chars.values()
                    if (char["type"] in ("motion", "occupancy") or char["service_type"] == "state")
                    and not self.house_index.accessories[char["accessory_id"]]["reachable"]
                }
                self.invalidate_house_readings(unreachable)
                for char in self.house_index.chars.values():
                    if char["id"] in self.house_unreported:
                        char["seen"] = False
                readings = [
                    (event, ts, self.apply_house_reading(event, ts)) for event, ts in overlap
                ]
                self.house_snapshot_ready = True
                self.house.rebuild(self.house_index, fresh=fresh)
                for event, ts, changes in readings:
                    self.evaluate_house_reading(
                        event, ts, changes, managed_only=True, reconciled=fresh
                    )
            except CapabilityError as exc:
                self.last_error = exc.code
                self.index_ready = False
                self.index.reset_health()
                log.warning("Routine engine: HomeRelay unavailable (%s)", exc.code)
            finally:
                self.house_overlap = None
            if self.house_snapshot_ready:
                self.compute_house(occupancy_only=True, reconciled=fresh)

    def apply_house_reading(self, event, ts):
        kind = event.get("type")
        index = self.house_index
        if kind == "characteristic":
            cid = event.get("characteristicId")
            char = index.chars.get(cid)
            if not char or not index.accessories[char["accessory_id"]]["reachable"]:
                return []
            unseen = not char["seen"]
            updates = index.apply(event, ts)
            if updates and cid in self.house_unreported and char["value"] in (0, 1):
                self.house_unreported.remove(cid)
                self.save_house_unreported()
            if updates and unseen and updates[0][0] == "repeat" and char["value"] is not None:
                char["since_ms"] = ts
                return [("observed", cid, char["value"])]
            return updates
        updates = index.apply(event, ts)
        if kind == "reachability" and event.get("reachable") is False:
            aid = event.get("accessoryId")
            cids = {
                cid
                for cid, char in index.chars.items()
                if char["accessory_id"] == aid
                and (char["type"] in ("motion", "occupancy") or char["service_type"] == "state")
            }
            self.invalidate_house_readings(cids)
            for cid in cids:
                index.chars[cid]["seen"] = False
        return updates

    def invalidate_house_readings(self, cids):
        if cids - self.house_unreported:
            self.house_unreported.update(cids)
            self.save_house_unreported()

    def save_house_unreported(self):
        self.store.set_meta("house_unreported", json.dumps(sorted(self.house_unreported)))

    def ingest_house(self, event, ts):
        event["_dog_motion"] = False
        event.pop("_presence_returned", None)
        event["_write_attribution"] = self.write_attribution(event, ts)
        if self.house_replay_before_ms is not None:
            if event.get("type") != "gap" and ts < self.house_replay_before_ms:
                return
            self.house_replay_before_ms = None
        if event.get("type") in ("gap", "homes"):
            self.house_snapshot_ready = False
        elif self.house_overlap is not None:
            self.house_overlap.append((event, ts))
        elif self.house_snapshot_ready:
            self.ingest_house_reading(event, ts)

    def ingest_house_reading(self, event, ts):
        self.evaluate_house_reading(event, ts, self.apply_house_reading(event, ts))

    def evaluate_house_reading(self, event, ts, changes, *, managed_only=False, reconciled=False):
        cid = event.get("characteristicId")
        was_dog = self.house.occupancies.suppress_motion(cid)
        event["_dog_motion"] = was_dog
        if not self.model_active or not changes or changes[0][0] == "repeat":
            return
        change = changes[0]
        if change[0] == "reachable":
            aid, cid = change[1], None
        else:
            cid = change[1]
            aid = self.house_index.chars[cid]["accessory_id"]
        action = self.house.occupancies.action(
            self.house_index, event, change, ts / 1000, self.clock()
        )
        rooms, person = self.house.occupancies.affected(self.house_index, aid, cid, action)
        if rooms or person:
            self.compute_house(
                occupancy_only=True,
                sensor_id=aid,
                sensor_ts=ts / 1000,
                cause=event.get("cause"),
                characteristic_id=cid,
                action=action,
                managed_only=managed_only,
                event_rooms=rooms,
                evaluate_person=person,
                reconciled=reconciled,
            )
        if not self.reconciling_start and self.house.occupancies.qualifies_as_return(
            self.house_index, change, action, ts / 1000
        ):
            event["_presence_returned"] = True
        event["_dog_motion"] = was_dog or self.house.occupancies.suppress_motion(cid)

    @contextlib.contextmanager
    def track_echo_write(self, aid, char, value, cause):
        if finite(value) or isinstance(value, bool):
            value = level(value, char)
        entry = EchoWrite(char["id"], char["type"], value, cause, int(self.clock() * 1000))
        key = (aid, char["id"], cause)
        inflight = self.inflight_echo_writes[key]
        inflight.append(entry)
        try:
            yield entry
        finally:
            inflight.remove(entry)
            if not inflight:
                del self.inflight_echo_writes[key]

    def remember_echo_write(self, aid, entry):
        entry.at = int(self.clock() * 1000)
        self.echo_writes.setdefault(aid, deque(maxlen=WRITES_PER_MINUTE)).append(entry)

    def write_attribution(self, event, ts):
        event.pop("_inferred_write_cause", None)
        cid = event.get("characteristicId")
        char = self.index.chars.get(cid)
        if not char or event.get("type") != "characteristic":
            return None
        aid = char["accessory_id"]
        if event.get("accessoryId", aid) != aid:
            return None
        writes = self.echo_writes.get(aid, ())
        via = event.get("via")
        cause = event.get("cause")
        origin = event.get("origin")
        value = event.get("value")
        direct = [
            entry
            for entry in writes
            if entry.characteristic_id == cid and 0 <= ts - entry.at <= OWN_WRITE_MS
        ]
        unattributed = via in (None, "outside", "homerelay") and not (cause or event.get("by"))
        # HomeRelay reports each write as it is sent. That receipt says nothing about the
        # device, and slow lamps confirm only at a poll some 20 s later, so it leaves the
        # pending targets for the first real observation.
        if value is not None and origin != "write":
            match = next(
                (entry for entry in direct if not entry.consumed and entry.value == value), None
            )
            # The first observation settles the pending targets for this characteristic,
            # even when attributed elsewhere or when the value differs from the target.
            for entry in direct:
                entry.consumed = True
            if isinstance(cause, str):
                for entry in self.inflight_echo_writes.get((aid, cid, cause), ()):
                    if entry.value != value or entry.at > ts or entry.consumed:
                        continue
                    entry.consumed = True
                    break
            if unattributed and direct and origin in (None, "notification", "poll", "scene"):
                if match:
                    event["_inferred_write_cause"] = match.cause
                    return "inferred"
                return "manual"
        if via == "homerelay":
            attributed = [entry for entry in writes if cause and cause == entry.cause]
            if not attributed and event.get("by") not in CONTROL_CLIENTS:
                return None
            candidates = attributed or [
                entry for entry in writes if 0 <= ts - entry.at <= COLOUR_ECHO_MS
            ]
            targets = [
                entry.value
                for entry in candidates
                if entry.characteristic_id == cid and entry.at <= ts
            ]
            if targets and origin in ("notification", "poll"):
                return "echo" if any(same(value, target) for target in targets) else "manual"
            return "echo"
        if via not in (None, "outside") or origin not in ("notification", "poll"):
            return None
        recent = [entry for entry in writes if 0 <= ts - entry.at <= COLOUR_ECHO_MS]
        if any(entry.characteristic_id == cid for entry in recent):
            return None
        sources = COLOUR_SIDE_EFFECTS.get(char["type"], ())
        return "echo" if any(entry.kind in sources for entry in recent) else None

    async def history_summary(self, characteristic_id, window_s):
        return await self.core.backends.get(
            "home",
            "/history/summary",
            params={"series": characteristic_id, "window": f"{window_s}s"},
        )

    async def follow(self):
        """Keeps one event stream open, resuming from the last handled seq."""
        delay = 1
        while True:
            try:
                await self.stream_once()
                delay = 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - any failure means reconnect
                self.connected = False
                self.last_error = type(exc).__name__
            if not self.connected:
                self.house_snapshot_ready = False
                self.index.reset_health()
                self.schedule_expiry()
            if not self.initial_snapshot.is_set():
                if not self.index_ready:
                    await self.refresh_index()
                    self.rebuild()
                    self.reconcile_held()
                self.initial_snapshot.set()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def stream_once(self):
        backends = self.core.backends
        settings = backends.settings("home")
        params = {}
        self.save_position()
        if (seq := self.store.meta("homerelay_seq")) is not None:
            params["since"] = seq
        if store := self.store.meta("homerelay_store"):
            params["store"] = store
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=60)
        async with backends.session.get(
            settings["url"] + "/events",
            params=params,
            headers=backends.headers("home"),
            timeout=timeout,
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise CapabilityError("backend_error", f"home: events HTTP {response.status}")
            store_id = response.headers.get("X-HomeRelay-Store")
            self.replay.reconnect(self.event_cursor(), store, store_id)
            if store_id != store:
                self.index.reset_observations()
            if store_id:
                self.stream_store = store_id
                self.store.set_meta("homerelay_store", store_id)
            else:
                self.stream_store = ""
            self.connected = True
            self.device_reports.clear()
            self.scene_engine.invalidate_sync()
            # On resume, the prefix consists of historical events already covered
            # by the new snapshot. After reaching the live edge, use stream order.
            self.house_replay_before_ms = int(self.clock() * 1000) if seq else None
            frames = asyncio.Queue(maxsize=1024)
            async with asyncio.TaskGroup() as group:
                group.create_task(self.read_frames(response, frames, self.house_replay_before_ms))
                await self.refresh_index()
                self.rebuild()
                self.reconcile_held()
                self.initial_snapshot.set()
                self.schedule_scenes()
                while (item := await frames.get()) is not None:
                    frame, event = item
                    if frame.get("event") == "keepalive":
                        self.replay.history_caught_up()
                    else:
                        await self.on_frame(frame, event, house_ingested=True)
        self.connected = False

    async def read_frames(self, response, frames, replay_before=None):
        frame = {}
        async for raw in response.content:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line == "":
                if "data" in frame:
                    try:
                        event = json.loads(frame["data"])
                    except ValueError:
                        event = None
                    if isinstance(event, dict):
                        received = self.clock()
                        frame["_received_ms"] = int(received * 1000)
                        ts = parse_ts(event.get("ts"))
                        event.pop("_advisor_received", None)
                        if (
                            ts is not None
                            and (replay_before is None or ts >= replay_before)
                            and 0 <= received * 1000 - ts <= 120_000
                        ):
                            event["_advisor_received"] = received
                        ts = ts or int(received * 1000)
                        self.ingest_house(event, ts)
                        frames.put_nowait((frame, event))
                frame = {}
            elif line == ": keepalive":
                frames.put_nowait(({"event": "keepalive"}, None))
            elif not line.startswith(":"):
                key, _, value = line.partition(":")
                frame[key] = value[1:] if value.startswith(" ") else value
        await frames.put(None)

    async def on_frame(self, frame, event=None, *, house_ingested=False):
        if event is None:
            try:
                event = json.loads(frame["data"])
            except ValueError:
                return
        if frame.get("event") == "gap" or event.get("type") == "gap":
            # Missed events: start from the current state instead.
            self.replay.history_gap()
            self.index.reset_observations()
            self.device_reports.clear()
            with journal_guard("clear device values after a stream gap"):
                self.journal.reconcile_devices(self.stream_store)
            await self.refresh_index()
            self.rebuild()
            self.reconcile_held()
        else:
            seq = frame.get("id", "")
            await self.on_event(
                event,
                house_ingested=house_ingested,
                seq=int(seq) if seq.isdigit() else None,
                received_ms=frame.get("_received_ms"),
            )
        if (seq := frame.get("id")) and seq.isdigit():
            # Saved every tick (and on close), not per event.
            self.pending_seq = seq

    async def on_event(self, event, *, house_ingested=False, seq=None, received_ms=None):
        now = int(self.clock() * 1000)
        received = now if received_ms is None else received_ms
        cid = event.get("characteristicId")
        button = self.index.chars.get(cid, {}).get("type") == "buttonEvent"
        ts = parse_ts(event.get("ts")) or (received if button else now)
        if button and received - ts > STALE_BUTTON_MS:
            return
        if not house_ingested:
            self.ingest_house(event, ts)
        if event.get("type") == "homes":
            await self.refresh_index()
            self.rebuild()
            return
        self.replay.observe(event, at=ts / 1000, seq=seq)
        if event.get("type") == "reachability" and (aid := event.get("accessoryId")):
            reachable = event.get("reachable")
            self.device_reports.reachability(aid, reachable, ts / 1000)
            if reachable is False:
                for cid in self.index.accessories.get(aid, {}).get("char_ids", ()):
                    self.device_reports.values.pop(cid, None)
                    self.device_reports.trusted.pop(cid, None)
        if self.index.chars.get(cid, {}).get("type") in ("lockState", "currentTemperature"):
            self.device_reports.save(cid, event, event.get("_advisor_received"))
        with journal_guard("record a device event"):
            self.journal.device(event, ts / 1000, stream=self.stream_store, seq=seq)
            self.dog_walks.observe(event, ts / 1000, self.stream_store, seq)
        changes = self.index.apply(event, ts, seq=seq)
        if event.get("_presence_returned"):
            self.emit_event("returned", cause=event.get("cause"))
        if self.paused():
            self.replay.state_changed()
        if now - ts <= STALE_EVENT_S * 1000 and self.house.model.get("scenes"):
            with journal_guard("observe scene activity"):
                self.scene_engine.observed(event, changes, ts / 1000, seq)
        if not changes:
            return
        live = button or now - ts <= STALE_EVENT_S * 1000
        cause = event.get("cause")
        for change in changes:
            if change[0] in ("value", "repeat"):
                cid = change[1]
                self.update_held(cid, ts, suppress=event.get("_dog_motion", False))
                if live:
                    await self.device_triggers(change, event, cause)
            elif change[0] == "reachable":
                await self.reachability(change, ts, live, cause)
        self.changed.set()
        self.changed = asyncio.Event()
        await self.check_until()

    # MARK: - Watches

    def rebuild(self):
        self.device_watch.clear()
        self.held_watch.clear()
        self.reach_watch.clear()
        if not self.index_ready:
            return
        for routine, version in self.versions.items():
            for i, t in enumerate(version["definition"]["triggers"]):
                try:
                    if t["kind"] == "device":
                        for _aid, cid in self.index.resolve(t["device"]):
                            self.device_watch[cid].append((routine, i))
                    elif t["kind"] == "held":
                        for aid, cid in self.index.resolve(t["device"]):
                            self.held_watch[cid].append((routine, i, aid))
                    elif t["kind"] == "reachability":
                        for aid in self.index.accessories_for(t["device"]):
                            self.reach_watch[aid].append((routine, i))
                except Unresolved as exc:
                    log.warning("Routine %s trigger %d: %s", routine, i, exc)

    def trigger_info(self, routine, i, **extra):
        t = self.versions[routine]["definition"]["triggers"][i]
        info = {"kind": t["kind"], "index": i, **extra}
        if "id" in t:
            info["id"] = t["id"]
        return info

    async def device_triggers(self, change, event, cause):
        cid = change[1]
        if event.get("_dog_motion") or self.house.occupancies.suppress_motion(cid):
            return
        c = self.index.chars.get(cid)
        for routine, i in list(self.device_watch.get(cid, [])):
            t = self.versions[routine]["definition"]["triggers"][i]
            if change[0] == "value":
                old, new = change[2], change[3]
                if not crossed(c["type"], old, new, t):
                    continue
            else:
                old = new = change[2]
                if c["type"] != "buttonEvent" or not crossed(
                    c["type"], None, new, {k: v for k, v in t.items() if k == "to"}
                ):
                    continue
            await self.fire(
                routine,
                self.trigger_info(
                    routine,
                    i,
                    accessory=event.get("accessory"),
                    room=event.get("room"),
                    accessory_id=c["accessory_id"],
                    characteristic=c["type"],
                    value=new,
                    previous=old,
                ),
                cause,
            )

    def held_true(self, t, aid, cid):
        a = self.index.accessories.get(aid)
        c = self.index.chars.get(cid)
        if (
            not a
            or not c
            or not a["reachable"]
            or not c["seen"]
            or self.house.occupancies.suppress_motion(cid)
        ):
            return False  # Unknown time never counts towards a hold.
        return bool(check_value(c["type"], c["value"], t["test"]))

    def update_held(self, cid, ts, *, suppress=False):
        for routine, i, aid in self.held_watch.get(cid, []):
            t = self.versions[routine]["definition"]["triggers"][i]
            if not suppress and self.held_true(t, aid, cid):
                self.store.hold(routine, i, aid, ts)
            else:
                self.store.release(routine, i, aid)

    def reconcile_held(self):
        """On start or after a gap: holds match current values (time already held is kept)."""
        now = int(self.clock() * 1000)
        for cid, entries in self.held_watch.items():
            for routine, i, aid in entries:
                t = self.versions[routine]["definition"]["triggers"][i]
                if self.held_true(t, aid, cid):
                    # Count from when the value last changed, as far as we know it.
                    since = min(now, self.index.chars[cid]["since_ms"])
                    self.store.hold(routine, i, aid, since)
                else:
                    self.store.release(routine, i, aid)
        for aid, entries in self.reach_watch.items():
            for routine, i in entries:
                t = self.versions[routine]["definition"]["triggers"][i]
                if t["for_s"] and self.index.accessories[aid]["reachable"] == t["reachable"]:
                    self.store.hold(routine, i, aid, now)
                else:
                    self.store.release(routine, i, aid)

    async def reachability(self, change, ts, live, cause):
        _, aid, _, reachable = change
        for cid, entries in self.held_watch.items():
            for _routine, _i, held_aid in entries:
                if held_aid == aid:
                    self.update_held(cid, ts)
        for routine, i in list(self.reach_watch.get(aid, [])):
            t = self.versions[routine]["definition"]["triggers"][i]
            if reachable != t["reachable"]:
                self.store.release(routine, i, aid)
            elif t["for_s"]:
                self.store.hold(routine, i, aid, ts)
            elif live:
                await self.fire(
                    routine,
                    self.trigger_info(
                        routine,
                        i,
                        accessory=self.index.label(aid),
                        accessory_id=aid,
                        reachable=reachable,
                    ),
                    cause,
                )

    # MARK: - Switchboard events

    def on_service_event(self, event, service):
        """From the monitor (synchronous): fire matching `event:` triggers."""
        self.emit_event(event, service=service)

    def emit_event(self, event, *, service=None, cause=None):
        matches = [
            (routine, i)
            for routine, version in self.versions.items()
            for i, t in enumerate(version["definition"]["triggers"])
            if t["kind"] == "event" and t["name"] == event and t.get("service") in (None, service)
        ]
        for routine, i in matches:
            details = {"service": service} if service is not None else {}
            info = self.trigger_info(routine, i, event=event, **details)
            task = asyncio.get_running_loop().create_task(self.fire(routine, info, cause))
            key = f"event:{id(task)}"
            self.tasks[key] = task
            task.add_done_callback(partial(self.forget_task, key))

    def forget_task(self, key, _task):
        self.tasks.pop(key, None)

    # MARK: - Time

    async def tick_loop(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad tick must not stop the clock
                log.exception("Routine tick failed")
            await asyncio.sleep(TICK_S)

    async def tick(self):
        self.save_position()
        self.notifications.tick()
        if self.initial_snapshot.is_set() or self.index_ready:
            with journal_guard("scan home issues"):
                self.issues.scan(self.index, live=self.connected and self.index_ready)
        await self.update_house()
        if self.connected and self.index_ready:
            with journal_guard("check home safety notices"):
                self.issues.safety_scan(self.index)
        self.publish_house(self.house.store.pending())
        self.schedule_scenes()
        self.replay.schedule()
        for routine, version in self.versions.items():
            if version["definition"]["mode"] == "queued":
                self.launch_next(routine)
        now = int(self.clock() * 1000)
        for row in self.store.all_held():
            version = self.versions.get(row["routine"])
            if not version or row["fired"]:
                continue
            t = version["definition"]["triggers"][row["trigger"]]
            if t["kind"] == "held" and any(
                (row["routine"], row["trigger"], row["accessory"]) in entries
                and self.house.occupancies.suppress_motion(cid)
                for cid, entries in self.held_watch.items()
            ):
                self.store.release(row["routine"], row["trigger"], row["accessory"])
                continue
            if now - row["since_ms"] >= t["for_s"] * 1000:
                self.store.mark_held_fired(row["routine"], row["trigger"], row["accessory"])
                await self.fire(
                    row["routine"],
                    self.trigger_info(
                        row["routine"],
                        row["trigger"],
                        accessory=self.index.label(row["accessory"]),
                        accessory_id=row["accessory"],
                        held_s=(now - row["since_ms"]) // 1000,
                        duration=format_duration((now - row["since_ms"]) // 1000),
                    ),
                    None,
                )
        for routine, version in list(self.versions.items()):
            for i, t in enumerate(version["definition"]["triggers"]):
                if t["kind"] not in ("time", "every", "sun"):
                    continue
                last = self.store.fired(routine, i) or int(
                    (version["approved_at"] or self.clock()) * 1000
                )
                key = (routine, version["hash"], i, last)
                if key not in self.next_cache:
                    if len(self.next_cache) > 500:
                        self.next_cache.clear()
                    self.next_cache[key] = self.next_fire(t, last)
                due = self.next_cache[key]
                if due is None or due > now:
                    continue
                self.store.set_fired(
                    routine, i, max(due, now) if now - due > MISFIRE_S * 1000 else due
                )
                if now - due <= MISFIRE_S * 1000:
                    await self.fire(
                        routine,
                        self.trigger_info(
                            routine,
                            i,
                            scheduled=datetime.fromtimestamp(due / 1000, self.zone).isoformat(),
                        ),
                        None,
                    )
                else:
                    self.skip(routine, f"{t['kind']} trigger missed by over 10 minutes")
        await self.check_until()
        if self.learning_task is None or self.learning_task.done():
            self.learning_task = asyncio.create_task(self.learning_tick())
        configuration = (
            id(self.house.model),
            self.house.value("house_mode"),
            self.house.value("time_of_day"),
        )
        if (self.advisor_task is None or self.advisor_task.done()) and (
            configuration != self.advisor_configuration or self.clock() >= self.advisor_next
        ):
            self.advisor_configuration = configuration
            self.advisor_next = self.clock() + 60
            self.advisor_task = asyncio.create_task(self.advisor_tick())

    def schedule_scenes(self):
        scenes = self.scene_engine
        if not self.house_snapshot_ready or self.reconciling_start:
            return
        if not (self.house.model.get("scenes") or scenes.next_coverage == 0):
            return
        if scenes.task is None or scenes.task.done():
            scenes.task = asyncio.create_task(self.maintain_scenes())

    async def maintain_scenes(self):
        try:
            await self.scene_engine.tick()
        except Exception:  # noqa: BLE001 - background failures must not stop routine scheduling
            log.exception("Scene maintenance failed")

    async def learning_tick(self):
        with journal_guard("run the learner tick"):
            await self.learner.tick()

    @staticmethod
    async def run_advisor(operation):
        try:
            await operation()
        except Exception as exc:  # noqa: BLE001 - advisor work is always exception-isolated
            log.warning("Home advisor work failed (%s)", type(exc).__name__)

    async def advisor_tick(self):
        await asyncio.gather(
            self.run_advisor(self.dog_walks.tick),
            self.run_advisor(self.window_advisor.tick),
        )

    def next_fire(self, t, after_ms):
        """The first scheduled time strictly after `after_ms`, in epoch ms."""
        after = datetime.fromtimestamp(after_ms / 1000, self.zone)
        if t["kind"] == "every":
            return after_ms + int(t["every_s"] * 1000)
        if t["kind"] == "time":
            for offset in range(9):
                day = (after + timedelta(days=offset)).date()
                if day.weekday() not in t["days"]:
                    continue
                ms = int(wall_time(day, t["at"], self.zone) * 1000)
                if ms > after_ms:
                    return ms
            return None
        if not self.evaluator.location:
            return None
        from .sun import next_event

        lat, lon = self.evaluator.location
        cursor = after
        for _ in range(9):
            hit = next_event(
                t["event"], cursor, lat, lon, self.zone, offset_minutes=t["offset_s"] / 60
            )
            if hit is None:
                return None
            if hit.astimezone(self.zone).weekday() in t["days"]:
                return int(hit.timestamp() * 1000)
            cursor = hit
        return None

    # MARK: - Firing

    async def fire(self, routine, info, cause, *, manual=False):
        version = self.versions.get(routine)
        run_id = self.house_run_id(routine, info)
        if (
            version is None
            or self.paused()
            or not self.transition_current(info)
            or (run_id and self.store.run(run_id) is not None)
        ):
            return None
        definition = version["definition"]
        depth = 0
        if isinstance(cause, str) and cause.startswith("routine:"):
            parent = self.store.run(cause.split(":", 1)[1])
            if parent:
                depth = parent["depth"] + 1
                if depth > MAX_DEPTH:
                    return self.skip(routine, f"chain deeper than {MAX_DEPTH}")
                # Never fire from a chain this routine is already part of.
                link, hops = parent, 0
                while link and hops <= MAX_DEPTH:
                    if link["routine"] == routine:
                        return self.skip(
                            routine, "its own action, directly or through another routine"
                        )
                    cause_up = link.get("cause") or ""
                    link = (
                        self.store.run(cause_up.split(":", 1)[1])
                        if cause_up.startswith("routine:")
                        else None
                    )
                    hops += 1
        if not manual:
            try:
                if "routines:read" in version["scopes"]:
                    self.core.policy.require_scope(version["author"], "routines:read")
                cooldown = self.resolve_value(definition["cooldown_s"], ("duration",), 0, 86400)
            except CapabilityError as exc:
                return self.skip(routine, str(exc))
            except StepFailed as exc:
                failed = self.journal_run(version, info, cause, depth, run_id=run_id)
                self.finish_run(failed["run_id"], "failed", f"{exc.code}: {exc}")
                return failed["run_id"]
            last = self.store.last_started(routine) if cooldown else None
            if last is not None and self.clock() - last < cooldown:
                return self.skip(routine, "cooling down")
        if not manual:
            notes = []
            ok = await self.evaluator.evaluate(
                definition.get("conditions"), {"trigger": info, "author": version["author"]}, notes
            )
            if ok is not True:
                return self.skip(
                    routine,
                    "conditions " + ("unknown: " + "; ".join(notes) if ok is None else "not met"),
                )
        if (
            self.paused()
            or self.versions.get(routine) is not version
            or not self.transition_current(info)
            or (run_id and self.store.run(run_id) is not None)
        ):
            return None
        mode = definition["mode"]
        running = self.running[routine]
        if running:
            if mode == "single":
                return self.skip(routine, "already running")
            if mode == "restart":
                for run_id in list(running):
                    self.cancel(run_id, "superseded")
            elif mode == "queued":
                if len(self.store.queued_runs(routine)) >= definition["max_runs"]:
                    return self.skip(routine, "queue full")
                self.journal_run(version, info, cause, depth, run_id=run_id, status="queued")
                return "queued"
            elif mode == "parallel" and len(running) >= definition["max_runs"]:
                return self.skip(routine, "at max_runs")
        return self.start_run(version, info, cause, depth, run_id=run_id)

    def skip(self, routine, reason):
        self.skips[routine] = {"at": self.clock(), "reason": reason}
        with journal_guard("record a skipped run"), self.store.db:
            self.journal.record("skip", routine=routine, reason=reason)
        return None

    def finish_run(self, run_id, status, error=None, *, explicit_stop=False):
        self.store.finish_run(
            run_id,
            status,
            error,
            on_finish=partial(self.record_finished_run, explicit_stop=explicit_stop),
        )

    def record_finished_run(self, run, *, explicit_stop):
        with journal_guard("record a finished run"), self.store.db:
            self.journal.finish_run(run, explicit_stop=explicit_stop)
        if run["status"] in ("failed", "indeterminate"):
            self.notify_failure(run["run_id"], run["routine"], run["status"], run["error"] or "")

    def journal_run(self, version, info, cause, depth, *, run_id=None, status="running"):
        run_id = run_id or "run_" + ulid()
        ctx = Execution.new("routine", causation_id=run_id)
        self.store.add_run(
            run_id,
            version["routine"],
            version["hash"],
            info,
            depth,
            cause,
            ctx.trace_id,
            status=status,
        )
        return self.store.run(run_id)

    def start_run(self, version, info, cause, depth, *, run_id=None):
        run = self.journal_run(version, info, cause, depth, run_id=run_id)
        self.launch(run, version)
        return run["run_id"]

    def launch(self, run, version):
        run_id = run["run_id"]
        task = self.tasks.get(run_id)
        if task is not None and not task.done():
            return
        if not self.transition_current(run["trigger"]):
            self.finish_run(run_id, "superseded", "newer house transition")
            return
        for old_id, routine in list(self.cleaning.items()):
            if routine == version["routine"] and self.store.newer_run_started(old_id, routine):
                self.cancel(old_id, "cleanup_superseded")
        self.running[version["routine"]].add(run_id)
        self.tasks[run_id] = task = asyncio.create_task(self.execute(run, version))
        task.add_done_callback(partial(self.finish_unstarted, version["routine"], run_id))

    def finish_unstarted(self, routine, run_id, task):
        if self.tasks.get(run_id) is task and task.cancelled():
            # A restart-mode trigger can cancel before execute enters its try block.
            if reason := self.cancel_reasons.pop(run_id, None):
                self.finish_run(run_id, reason)
            self.forget(routine, run_id)

    def cancel(self, run_id, reason):
        if task := self.tasks.get(run_id):
            self.cancel_reasons[run_id] = reason
            task.cancel()

    def current_run_version(self, run):
        version = self.versions.get(run["routine"])
        if (
            version
            and run["hash"] == version["hash"]
            and run["generation"] == self.store.generation(run["hash"])
        ):
            return version
        return None

    def resume_runs(self, runs):
        for run in runs:
            version = self.current_run_version(run)
            if version is None:
                self.finish_run(run["run_id"], "cancelled", "routine no longer active")
            elif run["status"] != "queued":
                self.launch(run, version)
        for routine in dict.fromkeys(run["routine"] for run in runs if run["status"] == "queued"):
            self.launch_next(routine)

    def launch_next(self, routine):
        if self.running[routine] or self.paused():
            return
        for run in self.store.queued_runs(routine):
            if version := self.current_run_version(run):
                self.store.begin_queued_run(run["run_id"])
                self.launch(run, version)
                if self.running[routine]:
                    return
            else:
                self.finish_run(run["run_id"], "cancelled", "routine no longer active")

    async def check_until(self):
        for routine, run_ids in list(self.running.items()):
            version = self.versions.get(routine)
            until = version and version["definition"].get("until")
            if not until or not run_ids:
                continue
            observed_runs = tuple(run_ids)
            if await self.evaluator.evaluate(until, {"author": version["author"]}, []) is True:
                for run_id in observed_runs:
                    self.cancel(run_id, "stopped by until")

    # MARK: - Running

    async def execute(self, run, version):
        run_id = run["run_id"]
        routine = version["routine"]
        context = {
            "trigger": run["trigger"],
            "routine": {"name": routine, "version": version["version"]},
            "run": {"id": run_id},
        }
        ctx = Execution(
            trace_id=run["trace_id"] or Execution.new().trace_id,
            span_id=Execution.new().span_id,
            origin="routine",
            causation_id=run_id,
        )
        status, error, explicit_stop = "succeeded", None, False
        try:
            if not self.transition_current(run["trigger"]):
                raise Stop("superseded")
            status, error = await self.run_steps(run, version, context, ctx)
        except Stop as stop:
            explicit_stop = stop.reason == "stopped"
            status = "succeeded" if explicit_stop else stop.reason
        except asyncio.CancelledError:
            status = self.cancel_reasons.pop(run_id, "cancelled")
            if status == "cancelled":
                # Shutdown: leave it open so the next start resumes it.
                self.forget(routine, run_id)
                raise
        except StepFailed as exc:
            status, error = "failed", f"{exc.code}: {exc}"
        except Indeterminate as exc:
            status, error = "indeterminate", str(exc)
        except Exception as exc:  # noqa: BLE001 - a bug must end the run, not the engine
            log.exception("Routine %s run %s crashed", routine, run_id)
            status, error = "failed", f"internal: {type(exc).__name__}"
        self.finish_run(run_id, status, error, explicit_stop=explicit_stop)
        self.forget(routine, run_id)
        if (
            self.store.counts_as_failure(run_id)
            and self.store.recent_failures(routine, version["hash"]) >= BREAKER_FAILURES
            and self.current_run_version(run)
        ):
            with journal_guard("record circuit breaker"):
                self.store.disable_version(
                    version,
                    "breaker",
                    ulid(self.clock()),
                    f"{BREAKER_FAILURES} failed runs in a row",
                    on_change=lambda: self.journal.record(
                        "routine_state",
                        routine=routine,
                        by="circuit_breaker",
                        state="disabled",
                        reason="breaker",
                        version=version["version"],
                        hash=version["hash"],
                    ),
                )
            self.notify(
                f"routine:{routine}:breaker:{run_id}",
                f"Routine {routine} turned off",
                "The circuit breaker stopped the routine. "
                "Owner approval is required to re-enable it.",
                tier="digest",
                origin="rule_changed",
            )
            await self.reload()
        self.launch_next(routine)

    async def run_steps(self, run, version, context, ctx):
        definition = version["definition"]
        run_id = run["run_id"]
        marker = self.store.step(run_id, "on_error")
        if marker:
            failure = marker["output"] or marker["detail"]
        else:
            status = "failed"
            try:
                runtime = definition.get("max_runtime_s")
                if runtime is not None:
                    timer = self.store.step(run_id, "max_runtime")
                    if timer:
                        deadline = timer["output"]["deadline"]
                    else:
                        deadline = run["started_at"] + self.resolve_value(
                            runtime, ("duration",), 1, MAX_RUNTIME
                        )
                        self.store.record_decision(
                            run_id, "max_runtime", "max_runtime", {"deadline": deadline}
                        )
                    if self.clock() >= deadline:
                        self.check_interrupted_run(run_id)
                        raise RuntimeExceeded
                    timeout = asyncio.timeout(deadline - self.clock())
                    run = {**run, "deadline": deadline, "runtime_timeout": timeout}
                    try:
                        async with timeout:
                            await self.steps(run, version, definition["steps"], "", context, ctx)
                    except TimeoutError:
                        if not timeout.expired():
                            raise
                        raise RuntimeExceeded from None
                    self.check_runtime(run)
                else:
                    await self.steps(run, version, definition["steps"], "", context, ctx)
                return "succeeded", None
            except RuntimeExceeded:
                status, error, path = "stopped", "max_runtime", "max_runtime"
            except StepFailed as exc:
                error, path = f"{exc.code}: {exc}", getattr(exc, "path", "start")
            failure = {"status": status, "reason": error, "step": path}
            failure["cleanup_deadline"] = self.clock() + definition.get("on_error", {}).get(
                "timeout_s", 120
            )
            self.store.start_step(run_id, "on_error", "on_error", failure)
        if not marker or marker["status"] == "started":
            handler = definition.get("on_error", {})
            routine = version["routine"]
            message = str(failure["reason"])
            if handler.get("notify"):
                message = f"{routine}, step {failure['step']}: {message}"
            if failure["status"] in ("failed", "stopped"):
                self.notify_failure(run_id, routine, failure["status"], message)
            await self.cleanup(run, version, context, ctx, handler, failure)
        return failure["status"], failure["reason"]

    async def cleanup(self, run, version, context, ctx, handler, failure):
        run_id, routine = run["run_id"], version["routine"]
        self.check_interrupted_run(run_id, prefix="on_error.")
        items = handler.get("steps", ())
        state, reason = "done", None
        deadline = failure.get("cleanup_deadline")
        if deadline is None:
            marker = self.store.step(run_id, "on_error")
            deadline = marker["started_at"] + handler.get("timeout_s", 120)
        if items:
            if self.store.newer_run_started(run_id, routine):
                state, reason = "skipped", "newer_run"
            elif self.clock() >= deadline:
                state, reason = "stopped", "cleanup_timeout"
            else:
                self.cleaning[run_id] = routine
                timer = asyncio.timeout(deadline - self.clock())
                try:
                    async with timer:
                        await self.steps(
                            {
                                **run,
                                "deadline": deadline,
                                "runtime_timeout": timer,
                                "cleanup": True,
                            },
                            version,
                            items,
                            "on_error.",
                            context,
                            ctx,
                        )
                except (RuntimeExceeded, TimeoutError):
                    state, reason = "stopped", "cleanup_timeout"
                except asyncio.CancelledError:
                    if self.cancel_reasons.get(run_id) != "cleanup_superseded":
                        raise
                    self.cancel_reasons.pop(run_id)
                    state, reason = "skipped", "newer_run"
                except Stop as stop:
                    state, reason = "skipped", stop.reason
                except StepFailed:
                    state, reason = "failed", "cleanup_step_failed"
                finally:
                    self.cleaning.pop(run_id, None)
        self.store.finish_step(
            run_id,
            "on_error",
            state,
            {**failure, "cleanup_status": state, "cleanup_reason": reason},
            error=reason,
        )

    def check_interrupted_run(self, run_id, *, prefix=""):
        """An interrupted non-repeatable action takes precedence over a deadline."""
        for row in self.store.steps(run_id):
            detail = row["detail"] or {}
            if (
                not row["path"].startswith(prefix)
                or row["status"] != "started"
                or not detail.get("nonrepeatable")
            ):
                continue
            if approval_id := detail.get("approval_id"):
                try:
                    if self.core.approvals.get(approval_id)["status"] != "used":
                        continue
                except CapabilityError:
                    pass
            raise Indeterminate(
                f"step {row['path']} ({row['kind']}) was running when Switchboard stopped"
            )

    def notify_failure(self, run_id, routine, status, message):
        return self.notify(
            f"routine:{run_id}:failure",
            f"Routine {routine} {status}",
            message,
            tier="digest",
            group=routine,
            cooldown=3600,
        )

    def check_runtime(self, run):
        if run.get("cleanup") and self.store.newer_run_started(run["run_id"], run["routine"]):
            raise Stop("newer_run")
        if "deadline" in run and self.clock() >= run["deadline"]:
            raise RuntimeExceeded

    def forget(self, routine, run_id):
        self.running[routine].discard(run_id)
        self.tasks.pop(run_id, None)

    async def steps(self, run, version, items, prefix, context, ctx):
        for i, step in enumerate(items):
            await self.step(run, version, step, f"{prefix}{i}", context, ctx)

    def paused(self):
        """The owner's switch, or a State named "Routines paused" that's on
        (so routines can be paused from the Home app)."""
        if self.store.paused:
            return True
        for a in self.index.accessories.values():
            if a["room"] == "States" and a["name"].casefold() == "routines paused":
                c = self.index.chars.get(a["id"] + ":on")
                return bool(c and c["value"] is True)
        return False

    def check_switches(self, version, run=None):
        if self.paused():
            raise Stop("paused")
        if "routines:read" in version["scopes"]:
            try:
                self.core.policy.require_scope(version["author"], "routines:read")
            except CapabilityError as exc:
                raise StepFailed(exc.code, str(exc)) from None
        current = self.store.version(hashed=version["hash"])
        if current is None or current["status"] != "active":
            raise Stop("disabled")
        if (
            run is not None
            and "generation" in run
            and (run["generation"] != self.store.generation(version["hash"]))
        ):
            raise Stop("superseded")

    async def step(self, run, version, step, path, context, ctx):
        try:
            return await self.execute_step(run, version, step, path, context, ctx)
        except (Stop, Break, Indeterminate, RuntimeExceeded):
            raise
        except Exception as exc:
            if isinstance(exc, StepFailed):
                failure = exc
            else:
                log.exception("Routine step %s (%s) crashed", path, step["kind"])
                failure = StepFailed("internal", type(exc).__name__)
            child_path = getattr(failure, "path", None)
            if child_path is None or step.get("continue_on_error"):
                failure.path = path
                run_id = run["run_id"]
                row = self.store.step(run_id, path)
                if row is None:
                    self.store.start_step(run_id, path, step["kind"])
                output = failure.output
                if child_path:
                    output = {**((row or {}).get("output") or {}), "failed_step": child_path}
                self.store.finish_step(
                    run_id, path, "failed", output=output, error=f"{failure.code}: {failure}"
                )
            if not step.get("continue_on_error"):
                raise failure from None

    async def execute_step(self, run, version, step, path, context, ctx):
        self.check_switches(version, run)
        self.check_runtime(run)
        run_id = run["run_id"]
        kind = step["kind"]
        journal = self.store.step(run_id, path)
        if journal and journal["status"] == "failed":
            if step.get("continue_on_error"):
                return None
            code, _, message = (journal["error"] or "failed").partition(": ")
            raise StepFailed(code, message, output=journal["output"])
        if journal and journal["status"] == "done":
            if kind == "break":
                raise Break
            if kind == "stop":
                raise Stop()
            if kind not in ("if", "choose"):
                return journal["output"]
        waiting = bool(journal and (journal["detail"] or {}).get("approval_id"))
        previous = (journal or {}).get("detail") or {}
        legacy_dynamic = self.dynamic_home_set(step) and previous.get("nonrepeatable")
        if (
            journal
            and journal["status"] == "started"
            and not waiting
            and (legacy_dynamic or not self.idempotent(step))
        ):
            raise Indeterminate(f"step {path} ({kind}) was running when Switchboard stopped")
        if kind in ("stop", "break"):
            self.store.start_step(run_id, path, kind)
            self.store.finish_step(run_id, path, "done")
            if kind == "break":
                raise Break
            raise Stop()
        if kind in ("if", "choose"):
            if journal and journal["status"] == "done":
                branch = journal["output"]["branch"]
            else:
                branch, notes, result, outcomes = await self.select_branch(
                    step, run, version["author"]
                )
                self.store.record_decision(
                    run_id,
                    path,
                    kind,
                    {
                        "branch": branch,
                        "result": result,
                        "notes": notes[:5],
                        **({"conditions": outcomes} if kind == "choose" else {}),
                    },
                )
            children = (
                step["branches"][branch]["steps"] if type(branch) is int else step.get(branch, ())
            )
            await self.steps(run, version, children, f"{path}.{branch}.", context, ctx)
            return None
        if kind == "repeat":
            completed = previous.get("next_iteration", 0)
            reason = "limit"
            self.store.start_step(run_id, path, kind, {"next_iteration": completed})
            for k in range(completed, step["count"]):
                await asyncio.sleep(0)
                self.check_switches(version, run)
                self.check_runtime(run)
                pass_path = f"{path}#{k}"
                guard = self.store.step(run_id, pass_path)
                if guard:
                    proceed = guard["output"]["proceed"]
                else:
                    notes = []
                    key = "while" if "while" in step else "until"
                    result = await self.evaluator.evaluate(
                        step.get(key),
                        {"trigger": run["trigger"], "author": version["author"]},
                        notes,
                    )
                    proceed = key not in step or (
                        result is True if key == "while" else result is not True
                    )
                    self.store.record_decision(
                        run_id,
                        pass_path,
                        "repeat",
                        {"proceed": proceed, "iteration": k, "notes": notes[:5]},
                    )
                if not proceed:
                    reason = "condition"
                    break
                try:
                    await self.steps(run, version, step["steps"], f"{pass_path}.", context, ctx)
                except Break:
                    completed = k + 1
                    reason = "break"
                    break
                completed = k + 1
                self.store.start_step(run_id, path, kind, {"next_iteration": completed})
            self.store.finish_step(
                run_id, path, "done", {"iterations": completed, "reason": reason}
            )
            return None
        wake_at = journal["wake_at"] if journal else None
        detail = journal["detail"] if journal else None
        if not self.idempotent(step):
            detail = {**(detail or {}), "nonrepeatable": True}
        if kind == "wait" and wake_at is None:
            wake_at = self.clock() + self.resolve_value(step["seconds"], ("duration",), 1, 86400)
        elif kind == "wait_until":
            if "target" in step and wake_at is None:
                next_ms = self.next_fire(step["target"], int(self.clock() * 1000))
                if next_ms is None:
                    raise StepFailed(
                        "no_wait_target", "No next clock or sun occurrence is available"
                    )
                wake_at = next_ms / 1000
            elif "target" not in step and wake_at is None:
                wake_at = self.clock() + self.resolve_value(
                    step["timeout_s"], ("duration",), 1, 86400
                )
                detail = {"for_s": self.resolve_value(step["for_s"], ("duration",), 0, MAX_RUNTIME)}
            if detail and "for_s" in detail:
                step = {**step, "for_s": detail["for_s"]}
        self.store.start_step(run_id, path, kind, detail, wake_at)
        try:
            output = await self.perform(run, version, step, path, context, ctx, wake_at, detail)
        except asyncio.CancelledError:
            if (timeout := run.get("runtime_timeout")) and timeout.expired():
                reason = "cleanup_timeout" if run.get("cleanup") else "max_runtime"
                self.store.finish_step(run_id, path, "stopped", error=reason)
            raise
        except RuntimeExceeded:
            reason = "cleanup_timeout" if run.get("cleanup") else "max_runtime"
            self.store.finish_step(run_id, path, "stopped", error=reason)
            raise
        except Stop:
            self.store.finish_step(run_id, path, "done", {"stopped": True})
            raise
        self.store.finish_step(run_id, path, "done", output)
        return output

    async def select_branch(self, step, run, author=None):
        notes = []
        inputs = {**run, "author": author}
        if step["kind"] == "if":
            result = await self.evaluator.evaluate(step["condition"], inputs, notes)
            return (
                ("then" if result is True else "else" if "else" in step else "none"),
                notes,
                result,
                [],
            )
        outcomes = []
        for index, branch in enumerate(step["branches"]):
            result = await self.evaluator.evaluate(branch["condition"], inputs, notes)
            outcomes.append("unknown" if result is None else result)
            if result is True:
                return index, notes, True, outcomes
            if result is None:
                notes.insert(0, f"Branch {index}: unknown")
        return ("otherwise" if "otherwise" in step else "none"), notes, False, outcomes

    @staticmethod
    def dynamic_home_set(step):
        return step["kind"] == "home.set" and (
            step.get("toggle")
            or any(isinstance(value, dict) and "by" in value for value in step["values"].values())
        )

    def idempotent(self, step):
        if step["kind"] == "call":
            cap = self.core.registry.capabilities.get(step["tool"])
            return bool(cap and cap.idempotent and cap.tier == "read")
        return step["kind"] in RESUMABLE

    async def perform(self, run, version, step, path, context, ctx, wake_at, detail):
        kind = step["kind"]
        if kind == "wait" or (kind == "wait_until" and "target" in step):
            while (remaining := wake_at - self.clock()) > 0:
                self.check_runtime(run)
                if "deadline" not in run:
                    await asyncio.sleep(remaining)
                else:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.changed.wait(), timeout=min(remaining, TICK_S))
            self.check_runtime(run)
            return {"met": True} if kind == "wait_until" else None
        if kind == "wait_until":
            return await self.wait_until(step, run, wake_at, version["author"])
        if kind in ("notify", "call"):
            self.expire_house()
            context = {**context, "var": self.house.values()}
        if kind == "notify":
            title = render(step["title"], context)
            body = render(step["message"], context)
            group = render(step.get("key"), context)
            cooldown = self.resolve_value(step.get("cooldown_s", 0), ("duration",), 0, MAX_RUNTIME)
            result = self.notify(
                f"routine:{run['run_id']}:{path}",
                str(title),
                str(body),
                tier=step.get("tier", "normal"),
                group=group,
                cooldown=cooldown,
                origin=version["routine"],
            )
            if result == "unavailable":
                raise StepFailed("notification_unavailable", "Could not save the notification")
            return {"notified": result == "queued", "delivery": result}
        if kind == "home.set":
            if self.dynamic_home_set(step):
                return await self.dynamic_home_write(run, version, step, ctx, path, detail)
            return await self.home_set(run, version, step, ctx)
        if kind in ("variable.set", "variable.reset", "event.fire"):
            tool = {
                "variable.set": "home_variable_set",
                "variable.reset": "home_variable_reset",
                "event.fire": "home_event_fire",
            }[kind]
            args = {key: step[key] for key in ("name", "value", "until") if key in step}
            result = await self.call_tool(run, version, tool, args, ctx)
            return {"name": step["name"], "status": result["status"]}
        if kind == "home.set_secure":
            return await self.home_set_secure(run, version, step, path, ctx, detail)
        if kind == "state.set":
            try:
                sid = state_id(self.index, step["state"])
            except Unresolved as exc:
                raise StepFailed("state_not_found", str(exc)) from None
            await self.call_tool(
                run, version, "home_state_set", {"state": sid, "on": step["on"]}, ctx
            )
            return {"state": sid, "on": step["on"]}
        if kind == "scene.run":
            try:
                return await self.scene_engine.run(
                    step["scene"],
                    version["author"],
                    ctx,
                    toggle=step["toggle"],
                    rooms=step.get("rooms"),
                    only_on=step.get("only_on", False),
                    run=run,
                    version=version,
                )
            except CapabilityError as exc:
                raise StepFailed(exc.code, str(exc)) from None
        if kind == "home.scene":
            scene = self.scene_id(step["scene"])
            await self.call_tool(run, version, "home_run_scene", {"scene_id": scene}, ctx)
            return {"scene_id": scene}
        if kind == "call":
            args = render(step["args"], context)
            result = await self.call_tool(
                run, version, step["tool"], args, ctx, path=path, detail=detail
            )
            return {"status": result.get("status")}
        raise StepFailed("unknown_step", f"Unknown step {kind}")

    async def wait_until(self, step, run, deadline, author):
        since = None
        while True:
            self.check_runtime(run)
            notes = []
            result = await self.evaluator.evaluate(
                step["condition"], {"trigger": run["trigger"], "author": author}, notes
            )
            now = self.clock()
            if result is True:
                since = now if since is None else since
                if now - since >= step["for_s"]:
                    return {"met": True}
            else:
                since = None
            if now >= deadline:
                if step["on_timeout"] == "stop":
                    raise Stop("succeeded")
                return {"met": False, "timed_out": True}
            waiter = self.changed
            remaining = deadline - now
            if since is not None:
                remaining = min(remaining, step["for_s"] - (now - since))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(waiter.wait(), timeout=max(0.05, min(remaining, TICK_S)))

    def accessories(self, sel):
        try:
            return self.index.accessories_for(sel)
        except Unresolved as exc:
            raise StepFailed("device_not_found", str(exc)) from None

    def write_headroom(self, aid):
        now = self.clock()
        window = self.writes[aid]
        while window and now - window[0] > 60:
            window.popleft()
        return WRITES_PER_MINUTE - len(window)

    def rate_check(self, aid):
        if self.write_headroom(aid) <= 0:
            raise StepFailed(
                "rate_capped",
                f"over {WRITES_PER_MINUTE} routine writes a minute to {self.index.label(aid)}",
            )
        self.writes[aid].append(self.clock())

    def live_characteristic(self, aid, name, *, power=False):
        device = self.index.accessories[aid]
        types = (name, "active") if power else (name,)
        matches = [
            self.index.chars[cid]
            for cid in device["char_ids"]
            if self.index.chars[cid]["type"] in types and self.index.chars[cid]["writable"]
        ]
        matches.sort(key=lambda c: (not c["primary"], c["type"] != name))
        if (
            not self.index_ready
            or not self.connected
            or not device["reachable"]
            or not matches
            or not matches[0]["readable"]
            or not matches[0]["write_reading"]
            or matches[0]["write_value"] is None
        ):
            raise StepFailed("unknown_state", f"{self.index.label(aid)} has unknown {name} state")
        char = matches[0]
        return {**char, "value": char["write_value"]}

    def home_actions(self, step, *, resolve=None, aids=None):
        aids = self.accessories(step["device"]) if aids is None else aids
        relative = {
            key
            for key, value in step["values"].items()
            if isinstance(value, dict) and "by" in value
        }
        expected = sorted(relative | ({"on"} if step.get("toggle") else set()))
        readings, unknown = {}, []
        for aid in aids:
            for key in expected:
                try:
                    char = self.live_characteristic(aid, key, power=key == "on")
                    value = char["value"]
                    valid = (
                        any(same(value, word_value(char["type"], word)) for word in ("on", "off"))
                        if key == "on"
                        else finite(value)
                    )
                    if not valid:
                        raise StepFailed(
                            "unknown_state", f"{self.index.label(aid)} has unknown {key} state"
                        )
                    readings[aid, key] = char
                except StepFailed as exc:
                    unknown.append(str(exc))
        if unknown:
            raise StepFailed("unknown_state", "; ".join(unknown))
        power = step["values"].get("on")
        powers = {}
        if step.get("toggle"):
            powers = {aid: readings[aid, "on"] for aid in aids}
            power = not any(same(c["value"], word_value(c["type"], "on")) for c in powers.values())
        all_actions = {}
        for aid in aids:
            ids = step.get("characteristic_ids", {})
            actions = []
            for key, value in step["values"].items():
                if key == "on":
                    continue
                action_id = ids.get(key, key)
                if isinstance(value, dict) and "by" in value:
                    char = readings[aid, key]
                    lo, hi = char.get("min"), char.get("max")
                    if not (finite(lo) and finite(hi) and lo <= hi):
                        raise StepFailed(
                            "unknown_bounds",
                            f"{self.index.label(aid)} has no valid bounds for {key}",
                        )
                    value = level(char["value"] + value["by"], char)
                    if value is None:
                        raise StepFailed("invalid_target", f"{self.index.label(aid)} rejects {key}")
                    action_id = char["id"]
                else:
                    value = (
                        resolve(value)
                        if resolve
                        else self.resolve_value(value, ("number", "percent"))
                    )
                actions.append({"action": "set", "characteristic": action_id, "value": value})
            if aid in powers:
                char = powers[aid]
                command = {
                    "action": "set",
                    "characteristic": char["id"],
                    "value": power if char["type"] == "on" else int(power),
                }
            elif type(power) is bool or ("on" in ids and power is not None):
                command = (
                    {"action": "set", "characteristic": ids["on"], "value": power}
                    if "on" in ids
                    else {"action": "on" if power else "off"}
                )
            else:
                command = None
            if command:
                actions.insert(0 if power else len(actions), command)
            all_actions[aid] = actions
        return all_actions

    async def dynamic_home_write(self, run, version, step, ctx, path, detail):
        run_id = run["run_id"]
        targets = (detail or {}).get("targets")
        aids = list(targets) if targets is not None else self.accessories(step["device"])
        try:
            self.core.policy.require_scope(version["author"], "home:read")
        except CapabilityError as exc:
            raise StepFailed(exc.code, str(exc)) from None
        async with contextlib.AsyncExitStack() as locks:
            for aid in sorted(aids):
                await locks.enter_async_context(self.dynamic_locks[aid])
            if targets is None:
                try:
                    await self.wait_for_cleanup(aids)
                except CapabilityError as exc:
                    raise StepFailed(exc.code, str(exc)) from None
                targets = self.home_actions(step, aids=aids)
            saved = {"targets": targets, "completed": dict((detail or {}).get("completed", {}))}
            self.store.start_step(run_id, path, step["kind"], saved)
            return await self.write_home_targets(run, version, targets, ctx, path=path, saved=saved)

    async def home_set(self, run, version, step, ctx):
        return await self.write_home_targets(run, version, self.home_actions(step), ctx)

    async def write_home_targets(self, run, version, targets, ctx, *, path=None, saved=None):
        done = []
        for aid, actions in targets.items():
            try:
                completed = saved["completed"].get(aid, 0) if saved else 0
                for i, action in enumerate(actions[completed:], completed + 1):
                    self.check_runtime(run)
                    if saved is not None or run.get("cleanup"):
                        self.check_switches(version, run)
                    args = {"accessory_id": aid, **action}
                    try:
                        await self.call_tool(run, version, "home_set", args, ctx)
                    except StepFailed as exc:
                        if saved is None or exc.code not in (
                            "backend_down",
                            "backend_invalid",
                            "timeout",
                            "internal_error",
                        ):
                            raise
                        self.check_runtime(run)
                        self.check_switches(version, run)
                        await self.call_tool(run, version, "home_set", args, ctx)
                    if saved is not None:
                        saved["completed"][aid] = i
                        self.store.start_step(run["run_id"], path, "home.set", saved)
            except StepFailed as exc:
                raise StepFailed(
                    exc.code,
                    str(exc),
                    output={
                        "accessories": done,
                        "failed_accessory": aid,
                        "failed_accessory_label": self.index.label(aid),
                        **({"completed_targets": saved["completed"]} if saved else {}),
                    },
                ) from None
            done.append(aid)
        return {"accessories": done}

    async def home_set_secure(self, run, version, step, path, ctx, detail):
        characteristic, value = SECURE_TARGETS[step["values"]["target"]]
        aids = self.accessories(step["device"])
        if len(aids) != 1:
            raise StepFailed("ambiguous", "home.set_secure acts on one device at a time")
        args = {
            "accessory_id": aids[0],
            "action": "set",
            "characteristic": characteristic,
            "value": value,
        }
        await self.call_tool(run, version, "home_set_secure", args, ctx, path=path, detail=detail)
        return {"accessory_id": aids[0], "target": step["values"]["target"]}

    def scene_id(self, ref):
        for scene in self.scenes:
            if ref.casefold() in (
                str(scene.get("id", "")).casefold(),
                str(scene.get("name", "")).casefold(),
            ):
                return scene["id"]
        raise StepFailed("scene_not_found", f"No scene '{ref}'")

    async def wait_for_cleanup(self, targets):
        if not self.cleanup_writes:
            return
        targets = set(targets)

        def conflicting():
            return {
                task
                for aid, task in self.cleanup_writes.items()
                if aid is None or None in targets or aid in targets
            }

        try:
            async with asyncio.timeout(CLEANUP_WRITE_WAIT_S):
                while pending := conflicting():
                    # Waiting on these requests never cancels them.
                    await asyncio.wait(pending)
        except TimeoutError:
            raise CapabilityError(
                "cleanup_write_pending", "An older home write is still pending"
            ) from None

    async def dispatch_home_write(self, targets, send):
        """Fence issued cleanup requests from every Home write to the same targets."""
        fence = ROUTINE_WRITE.get()
        if not fence and not self.cleanup_writes:
            return await send()
        run, version = fence if fence else ({}, None)
        targets = set(targets)
        await self.wait_for_cleanup(targets)

        def check_fence():
            if "generation" not in run:
                return
            try:
                self.check_switches(version, run)
                self.check_runtime(run)
            except (Stop, StepFailed, RuntimeExceeded):
                raise CapabilityError(
                    "routine_write_stopped", "The routine can no longer dispatch home writes"
                ) from None

        if not run.get("cleanup"):
            check_fence()
            return await send()

        async def dispatch():
            check_fence()
            return await send()

        task = asyncio.create_task(dispatch())
        for aid in targets:
            self.cleanup_writes[aid] = task

        def finished(done):
            for aid in targets:
                if self.cleanup_writes.get(aid) is done:
                    self.cleanup_writes.pop(aid)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def call_tool(self, run, version, tool, args, ctx, *, path=None, detail=None):
        cap = self.core.registry.capabilities.get(tool)
        if cap is None:
            raise StepFailed("unknown_capability", f"No tool {tool}")
        if cap.service == "home" and cap.tier != "read":
            target = args.get("accessory_id") or args.get("scene_id") or args.get("state") or tool
            self.rate_check(str(target))
        if cap.scope not in version["scopes"]:
            raise StepFailed(
                "scope_not_approved",
                f"{tool} needs {cap.scope}, which this version wasn't approved for",
            )
        prefix = "scene" if run.get("scene_actor") else "routine"
        token = ROUTINE_CAUSE.set(run.get("actor") or f"{prefix}:{run['run_id']}")
        low_risk = ROUTINE_LOW_RISK.set((version.get("approved_by") or "").endswith(" (low risk)"))
        fence = ROUTINE_WRITE.set((run, version))
        try:
            approval_id = (detail or {}).get("approval_id")
            result = (
                None if approval_id else await self.core.call(version["author"], tool, args, ctx)
            )
            if approval_id or (result or {}).get("status") == "approval_required":
                approval_id = approval_id or result["approval_id"]
                if path is not None:
                    self.store.start_step(
                        run["run_id"],
                        path,
                        "approval",
                        {"approval_id": approval_id, "nonrepeatable": True},
                    )
                self.store.set_run_status(run["run_id"], "waiting")
                if result:
                    self.notify(
                        f"routine:{run['run_id']}:{approval_id}",
                        f"Routine {version['routine']} needs your OK",
                        f"{result.get('summary', tool)}. Approve with: sb approve {approval_id}",
                        tier="urgent",
                    )
                await self.await_approval(approval_id)
                self.store.set_run_status(run["run_id"], "running")
                result = await self.core.call(
                    version["author"], tool, {**args, "approval_id": approval_id}, ctx
                )
        finally:
            ROUTINE_WRITE.reset(fence)
            ROUTINE_LOW_RISK.reset(low_risk)
            ROUTINE_CAUSE.reset(token)
        if not isinstance(result, dict) or result.get("status") == "error" or "error" in result:
            code = ((result or {}).get("error") or {}).get("code", "error")
            raise StepFailed(code, f"{tool} failed: {code}")
        return result

    def prepare_write_receipt(self, run, version, args):
        action = args["action"]
        if action == "toggle" or run.get("scene_actor") or run.get("actor"):
            return None
        characteristic = args.get("characteristic", "on")
        aid = args["accessory_id"]
        value = args.get("value") if action == "set" else action == "on"
        device = self.index.accessories.get(aid)
        if device:
            chars = [self.index.chars[cid] for cid in device["char_ids"]]
            for char in chars:
                if characteristic == char["id"]:
                    characteristic = char["type"]
                    break
            if characteristic == "on" and not any(c["type"] == "on" for c in chars):
                characteristic = "active"
            off = characteristic == "on" and same(value, False)
            at = self.clock() if off else None
            return partial(
                self.journal.write,
                run["run_id"],
                version["routine"],
                aid,
                characteristic,
                value,
                at=at,
                hold_s=self.journal.off_hold(run, at) if off else None,
            )
        return None

    async def await_approval(self, approval_id):
        while True:
            try:
                row = self.core.approvals.get(approval_id)
            except CapabilityError:
                raise Stop("denied") from None
            if row["status"] == "approved":
                return
            if row["status"] == "used":
                # Approved and spent, but the run stopped before recording the result.
                raise Indeterminate(
                    f"approval {approval_id} was used but the result wasn't recorded"
                )
            if row["status"] == "denied" or row["expires_at"] <= self.clock():
                raise Stop("denied" if row["status"] == "denied" else "approval expired")
            await asyncio.sleep(APPROVAL_POLL_S)

    def notify(
        self,
        key,
        title,
        body,
        *,
        tier="digest",
        group=None,
        cooldown=0,
        commit=True,
        expires_at=None,
        origin=None,
    ):
        kwargs = {"tier": tier, "group": group, "cooldown": cooldown, "origin": origin}
        if expires_at is not None:
            kwargs["expires_at"] = expires_at
        if not commit:
            return self.notifications.add(key, title, body, **kwargs)
        try:
            with self.core.storage.db:
                return self.notifications.add(key, title, body, **kwargs)
        except Exception as exc:  # noqa: BLE001 - best effort for engine notices
            log.error("Routine notification failed (%s)", type(exc).__name__)
            return "unavailable"

    # MARK: - Manual runs and plans

    async def run_manual(self, routine, client):
        version = self.versions.get(routine)
        if version is None:
            raise CapabilityError("not_found", "No active routine by that name")
        if not any(t["kind"] == "manual" for t in version["definition"]["triggers"]):
            raise CapabilityError("not_manual", "This routine has no manual trigger")
        if self.paused():
            raise CapabilityError("paused", "Routines are paused")
        index = next(
            i for i, t in enumerate(version["definition"]["triggers"]) if t["kind"] == "manual"
        )
        await self.ensure_running()
        return await self.fire(
            routine, self.trigger_info(routine, index, by=client), None, manual=True
        )

    async def plan(self, definition, model=None):
        """A dry run: what would fire, whether conditions pass now, and the calls
        the steps would make. Nothing is written."""
        if not self.index_ready and any(selectors(definition)):
            await self.refresh_index()
        now_ms = int(self.clock() * 1000)
        model = model if model is not None else self.house.model
        values = self.preview_values(model)
        run = {"house_model": model, "house_values": values}
        refs = [
            {"path": path, "var": ref["var"], "value": values.get(ref["var"])}
            for path, ref, *_ in value_references(definition)
            if isinstance(ref, dict)
        ]
        triggers = []
        for i, t in enumerate(definition["triggers"]):
            entry = {"index": i, "kind": t["kind"]}
            try:
                if t["kind"] in ("device", "held"):
                    entry["devices"] = [
                        self.index.label(a) for a, _ in self.index.resolve(t["device"])
                    ]
                elif t["kind"] == "reachability":
                    entry["devices"] = [
                        self.index.label(a) for a in self.index.accessories_for(t["device"])
                    ]
                elif t["kind"] in ("variable", "event"):
                    entry["name"] = t["name"]
                    if t["kind"] == "variable":
                        entry["value"] = values.get(t["name"])
                elif t["kind"] in ("time", "every", "sun"):
                    nxt = self.next_fire(t, now_ms)
                    entry["next"] = (
                        datetime.fromtimestamp(nxt / 1000, self.zone).isoformat() if nxt else None
                    )
            except Unresolved as exc:
                entry["problem"] = str(exc)
            triggers.append(entry)
        notes = []
        conditions = await self.evaluator.evaluate(definition.get("conditions"), run, notes)
        actions = []
        for path, step in routine_steps(definition):
            entry = {"path": path, "kind": step["kind"]}
            try:
                if step["kind"] in ("home.set", "home.set_secure"):
                    entry["devices"] = [
                        self.index.label(a) for a in self.index.accessories_for(step["device"])
                    ]
                    entry["values"] = {
                        field: values.get(v["var"]) if isinstance(v, dict) and "var" in v else v
                        for field, v in step["values"].items()
                    }
                    if step.get("toggle") or any(
                        isinstance(v, dict) and "by" in v for v in step["values"].values()
                    ):
                        entry["actions"] = self.home_actions(
                            step,
                            resolve=lambda v: values.get(v["var"]) if isinstance(v, dict) else v,
                        )
                    entry["tool"] = (
                        "home_set"
                        if step["kind"] == "home.set"
                        else "home_set_secure (asks you each time)"
                    )
                elif step["kind"] == "scene.run":
                    if step["scene"] not in model.get("scenes", {}):
                        raise Unresolved(f"No engine scene '{step['scene']}'")
                    scene, variant, targets, notes, gaps, problems = current_scene(
                        model,
                        step["scene"],
                        self.index,
                        values,
                        self.scene_engine.elevation(),
                        rooms=step.get("rooms"),
                    )
                    only_on = step.get("only_on", False)
                    if only_on:
                        notes.insert(0, "Apply only if on")
                    entry.update(
                        scene=step["scene"],
                        variant=variant,
                        notes=notes,
                        coverage_gaps=gaps,
                        problems=problems,
                        toggle=step["toggle"],
                        actions=[
                            dict(target.public(), values=fields)
                            for target in targets
                            if (fields := eligible(target, self.index, scene, only_on=only_on))
                        ],
                    )
                elif step["kind"] == "home.scene":
                    entry["scene_id"] = self.scene_id(step["scene"])
                elif step["kind"] == "state.set":
                    entry["state"] = state_id(self.index, step["state"])
                    entry["on"] = step["on"]
                elif step["kind"] == "call":
                    entry["tool"] = step["tool"]
                    entry["args"] = step["args"]
                elif step["kind"] in ("if", "choose"):
                    branch, branch_notes, matched, outcomes = await self.select_branch(step, run)
                    entry["now"] = matched
                    if step["kind"] == "choose":
                        entry["branch"] = branch
                        entry["conditions"] = outcomes
                    if branch_notes:
                        entry["notes"] = branch_notes[:5]
                elif "target" in step:
                    nxt = self.next_fire(step["target"], now_ms)
                    entry["next"] = (
                        datetime.fromtimestamp(nxt / 1000, self.zone).isoformat() if nxt else None
                    )
                elif step["kind"] in ("wait", "wait_until"):
                    fields = ("seconds",) if step["kind"] == "wait" else ("for_s", "timeout_s")
                    for field in fields:
                        value = step[field]
                        resolved = values.get(value["var"]) if isinstance(value, dict) else value
                        entry["seconds" if field == "timeout_s" else field] = resolved
                elif step["kind"] in ("variable.set", "variable.reset", "event.fire"):
                    entry.update({key: value for key, value in step.items() if key != "kind"})
            except (Unresolved, StepFailed) as exc:
                entry["problem"] = str(exc)
            actions.append(entry)
        return {
            "triggers": triggers,
            "conditions_now": conditions,
            "condition_notes": notes[:10],
            "steps": actions,
            **({"references": refs} if refs else {}),
        }

    # MARK: - House variables and events

    def preview_values(self, model):
        values = {}
        for name, var in model["variables"].items():
            if var == self.house.model["variables"].get(name) and name in self.house.records:
                value = self.house.value(name)
            elif var["type"] == "period":
                boundary = self.house.schedule(
                    var, self.clock(), self.zone, self.evaluator.location, {}
                ).current()
                value = boundary.value if boundary else None
            elif var["type"] == "occupancy":
                value = "unknown"
            else:
                value = var.get("default", var.get("value"))
            values[name] = value
        return values

    def resolve_value(self, value, units, minimum=None, maximum=None):
        if not isinstance(value, dict):
            return value
        self.expire_house()
        name = value["var"]
        var = self.house.model["variables"].get(name, {})
        resolved = self.house.value(name)
        if problem := reference_problem(name, var, resolved, units, minimum, maximum):
            raise StepFailed("invalid_variable_value", problem)
        return resolved

    def variable_condition(self, cond, run):
        name = cond["name"]
        run = run or {}
        model = run.get("house_model", self.house.model)
        definition = model["variables"].get(name)
        if "house_values" not in run:
            self.expire_house()
        value = run["house_values"].get(name) if "house_values" in run else self.house.value(name)
        if (
            definition is None
            or value is None
            or (definition["type"] in ("occupancy", "person_home") and value == "unknown")
        ):
            return None
        if "in" in cond or "is" in cond:
            candidates = cond["in"] if "in" in cond else [cond["is"]]
            return any(value == normalize_value(definition, item, read=True) for item in candidates)
        return check_value(None, value, cond)

    async def refresh_cloud(self):
        try:
            result = await self.core.backends.weather.read("now", {})
            self.weather_observation = result
            cloud = result.get("cloud_cover_percent")
            if (
                result.get("status") == "ok"
                and not result.get("stale")
                and type(cloud) in (int, float)
                and 0 <= cloud <= 100
            ):
                observed = datetime.fromisoformat(result["observed_at"]).timestamp()
                now = self.clock()
                if now - 3600 < observed <= now + 300:
                    self.house.cover = cloud
                    self.house.cover_until = observed + 3600
                    return
        except (CapabilityError, KeyError, TypeError, ValueError, OverflowError):
            pass
        self.house.cover = None
        self.house.cover_until = 0

    def journal_weather(self, at):
        weather = self.core.backends.weather
        observation = getattr(weather, "results", {}).get(("now", ())) or self.weather_observation
        if not observation or observation.get("stale") or observation.get("status") != "ok":
            return None, None
        try:
            observed = datetime.fromisoformat(observation["observed_at"]).timestamp()
        except (KeyError, TypeError, ValueError, OverflowError):
            return None, None
        if not at - 3600 < observed <= at + 300:
            return None, None
        cloud = observation.get("cloud_cover_percent")
        temp = observation.get("temp_f")
        return (
            cloud if finite(cloud) and 0 <= cloud <= 100 else None,
            temp if finite(temp) else None,
        )

    def check_cloud(self):
        weather = getattr(self.core.config, "weather", None) or {}
        if not weather.get("enabled") or not self.evaluator.location:
            return
        now = self.clock()
        if self.cloud_check_at is not None and now < self.cloud_check_at:
            return
        if self.cloud_task is not None and not self.cloud_task.done():
            return
        if any(
            v["type"] == "period"
            and any("dark" in e["start"] or "light" in e["start"] for e in v["schedule"])
            for v in self.house.model["variables"].values()
        ):
            if self.cloud_check_at is None and now >= self.house.cover_until:
                self.house.cloud_pending_until = now + INITIAL_CLOUD_GRACE_S
            self.cloud_check_at = now + 60
            self.cloud_task = asyncio.create_task(self.refresh_cloud())
            self.cloud_task.add_done_callback(self.cloud_ready)

    def cloud_ready(self, task):
        self.house.cloud_pending_until = 0
        if not task.cancelled() and self.loops:
            self.compute_house()

    async def update_house(self, *, occupancy_only=False):
        self.compute_house(occupancy_only=occupancy_only)

    def compute_house(
        self,
        *,
        occupancy_only=False,
        sensor_id=None,
        sensor_ts=None,
        cause=None,
        characteristic_id=None,
        action=None,
        holds=None,
        managed_only=False,
        event_rooms=None,
        evaluate_person=True,
        reconciled=False,
    ):
        if not self.model_active:
            return
        if not occupancy_only:
            self.check_cloud()
        if occupancy_only and self.house_overlap is not None and not managed_only:
            return
        occupancy_ready = self.connected and self.house_snapshot_ready
        changes = self.house.update_computed(
            self.clock(),
            self.zone,
            self.evaluator.location,
            self.house_index,
            occupancy_only=occupancy_only,
            sensor_id=sensor_id,
            sensor_ts=sensor_ts,
            cause=cause,
            characteristic_id=characteristic_id,
            compute_occupancy=occupancy_ready,
            action=action,
            holds=holds,
            managed_only=managed_only,
            event_rooms=event_rooms,
            evaluate_person=evaluate_person,
            reconciled=reconciled,
        )
        if occupancy_ready:
            char = self.house_index.chars.get(characteristic_id)
            detected = (
                (sensor_id, characteristic_id)
                if char and char["seen"] and char["value"] == 1
                else None
            )
            with journal_guard("record occupancy"):
                self.journal.presence(
                    changes, detected=detected, confirm_pending=not occupancy_only
                )
        self.publish_house(changes)
        self.schedule_expiry()

    def expire_house(self):
        """Apply due timed writes before the next read or write, even between ticks."""
        if not self.model_active:
            return
        self.check_cloud()
        now = self.clock()
        changes = self.house.expire(now, self.zone, self.evaluator.location)
        self.publish_house(changes)
        if changes or (self.house_snapshot_ready and self.house.hold_due(now)):
            self.compute_house(occupancy_only=True, managed_only=True)
        self.schedule_expiry()

    def schedule_expiry(self):
        deadline = self.house.next_expiry(
            include_holds=self.connected and self.house_snapshot_ready
        )
        if deadline == self.expiry_deadline:
            return
        if self.expiry_timer:
            self.expiry_timer.cancel()
        self.expiry_deadline = deadline
        self.expiry_timer = (
            asyncio.get_running_loop().call_later(
                max(0, deadline - self.clock()),
                self.expiry_due,
            )
            if deadline is not None
            else None
        )

    def expiry_due(self):
        self.expiry_timer = self.expiry_deadline = None
        self.expire_house()

    def publish_house(self, changes):
        if self.reconciling_start:
            return
        if changes:
            presence = next(
                (change["new"] for change in reversed(changes) if change["name"] == "person_home"),
                None,
            )
            self.replay.state_changed(arrival=presence == "home", unknown=presence == "unknown")
            with journal_guard("update scene variables"):
                self.scene_engine.variables_changed(changes)
            self.schedule_scenes()
            self.changed.set()
            self.changed = asyncio.Event()
        for event in changes:
            with journal_guard("record a house variable"):
                self.journal.variable(event)
            key = f"house:{event['seq']}"
            task = self.tasks.get(key)
            if task is None:
                task = self.tasks[key] = asyncio.create_task(self.dispatch_house(event))
                task.add_done_callback(partial(self.finish_house_dispatch, key))

    def finish_house_dispatch(self, key, task):
        self.tasks.pop(key, None)
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.error("House transition delivery failed (%s); will retry", type(exc).__name__)

    def transition_current(self, info):
        seq = info.get("house_seq")
        return seq is None or self.house.records.get(info["name"], {}).get("seq") == seq

    @staticmethod
    def house_run_id(routine, info):
        if "house_seq" in info:
            key = f"{info['house_seq']}:{routine}:{info['index']}".encode()
            return "run_" + sha256(key).hexdigest()[:26]
        return None

    async def dispatch_house(self, event):
        # A run's deterministic ID remains in the journal through this ack.
        # Recovery can replay the event without launching a second run.
        if self.house.keys.get(event["name"]) == event["definition"]:
            await self.house_triggers("variable", event["name"], event["ancestor"], event=event)
        self.house.store.acknowledge(event["seq"])
        await self.check_until()

    def bridge_gap(self, definition, event):
        """What a room was, for a routine, when its sensors come back from `unknown`.

        An outage is a gap in what we know, not something that happened in the room. Somebody
        walking in afterwards is an arrival, and a room found empty has been left. Still
        `unknown` means there is nothing to act on.
        """
        if definition is None or definition["type"] != "occupancy":
            return "unknown"
        at = event.get("at") or self.clock()
        before, since = self.house.store.before_gap(event["name"], at)
        if before not in ("occupied", "empty"):
            return "unknown"
        if before != event["new"]:
            return before
        delay = self.house.occupancy_delay(definition)
        if event["new"] == "occupied" and delay is not None and at - since > delay:
            # Long enough that the room would have emptied: this is a new visit.
            return "empty"
        return "unknown"

    async def house_triggers(self, kind, name, cause, *, event=None):
        matches = [
            (routine, version, i, trigger)
            for routine, version in self.versions.items()
            for i, trigger in enumerate(version["definition"]["triggers"])
            if trigger["kind"] == kind and trigger["name"] == name
        ]
        for routine, version, i, trigger in matches:
            if self.versions.get(routine) is not version:
                continue
            if event is not None:
                definition = self.house.model["variables"].get(name)
                old, new = event["old"], event["new"]
                if old == "unknown" and "unknown" not in (trigger.get("from"), trigger.get("to")):
                    old = self.bridge_gap(definition, event)
                if "unknown" in (old, new) and "unknown" not in (
                    trigger.get("from"),
                    trigger.get("to"),
                ):
                    continue
                if definition is None or any(
                    key in trigger and normalize_value(definition, trigger[key], read=True) != value
                    for key, value in (("to", new), ("from", old))
                ):
                    continue
                info = self.trigger_info(
                    routine,
                    i,
                    name=name,
                    old=old,
                    value=new,
                    cause=event["cause"],
                    house_seq=event["seq"],
                )
            else:
                info = self.trigger_info(routine, i, name=name, event=name)
            await self.fire(routine, info, cause)

    def validate_setting_references(self, name, value):
        definition = self.house.definition(name)
        if definition.get("unit") != "duration":
            return
        problems = [
            f"{routine} {path}: {problem}"
            for routine, version in self.versions.items()
            for path, ref, units, minimum, maximum in value_references(version["definition"])
            if isinstance(ref, dict) and ref["var"] == name
            if (problem := reference_problem(name, definition, value, units, minimum, maximum))
        ]
        if problems:
            raise CapabilityError("invalid_variable_value", "; ".join(problems))

    async def change_variable(self, name, source, cause, *, reset=False, value=None, until=None):
        while True:
            self.expire_house()
            record = self.house.records.get(name, {})
            task = self.tasks.get(f"house:{record.get('seq')}")
            if record.get("set_by") != "expiry" or task is None or task is asyncio.current_task():
                break
            await asyncio.shield(task)
        now = self.clock()
        if reset:
            self.validate_setting_references(name, self.house.definition(name).get("value"))
            change = self.house.reset(name, now, self.zone, self.evaluator.location, source, cause)
        else:
            change = self.house.set(
                name,
                value,
                until,
                now,
                self.zone,
                source,
                cause,
                validate_value=partial(self.validate_setting_references, name),
            )
        self.publish_house([change] if change else [])
        if change and self.house.definition(name).get("unit") == "duration":
            self.compute_house(occupancy_only=True, cause=cause)
        elif (
            change
            and self.house.model["variables"].get("person_home", {}).get("type") == "person_home"
        ):
            self.compute_house(occupancy_only=True, cause=cause, managed_only=True)
        self.schedule_expiry()
        return self.house.describe(name, now, self.zone, self.evaluator.location)

    def occupancy_hold(self, room, on, until, source, cause):
        self.expire_house()
        self.compute_house(occupancy_only=True, managed_only=True)
        now = self.clock()
        name, hold = self.house.occupancies.set_hold(room, on, until, now, self.zone, source)
        if self.connected and self.house_snapshot_ready:
            self.compute_house(
                occupancy_only=True, cause=cause, holds={name: hold}, managed_only=True
            )
        elif change := self.house.occupancies.hold_without_snapshot(name, hold, now, cause):
            self.publish_house([change])
        return self.house.describe(name, now, self.zone, self.evaluator.location)

    async def fire_house_event(self, name, source, cause):
        if name not in self.house.model["events"]:
            raise CapabilityError("not_found", f"No house event '{name}'")
        with journal_guard("record a named house event"), self.store.db:
            self.journal.record("event", name=name, by=source)
        await self.house_triggers("event", name, cause)
        return {"status": "fired", "name": name, "set_by": source}
