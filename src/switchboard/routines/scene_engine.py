"""Scene execution, adaptive follow and the Apple Home projection."""

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime

from ..domains.common import sanitize_text
from ..errors import CapabilityError
from ..execution import Execution, ulid
from .evaluate import same
from .journal import DAY, journal_guard, manual
from .risk import low_risk_accessory, scene_action_target, scene_matches
from .scene_model import (
    LEVELS,
    Action,
    coverage,
    current_scene,
    eligible,
    homekit_adaptive,
    homekit_overrides,
    level,
    number,
    power,
    scene_char,
    scene_targets,
    unknown_scene_rooms,
)

FOLLOW_S = 5 * 60
SYNC_S = 15 * 60
SYNC_RETRY_S = 60
MANUAL_S = 4 * 60 * 60
RESTORE_S = 7 * DAY
TOLERANCE = {"brightness": 5, "colorTemperature": 15}
THRESHOLD = {"brightness": 3, "colorTemperature": 10}


def close_enough(key, actual, desired):
    if key in TOLERANCE and number(actual) and number(desired):
        return abs(actual - desired) <= TOLERANCE[key]
    return same(actual, desired)


def apple_scene(scenes, ref, home, *, single_home):
    matches = scene_matches(ref, scenes)
    ids = [row for row in matches if same(row.get("id"), ref)]
    if ids:
        matches = ids
    viable = []
    for row in matches:
        known_home = row.get("home")
        if not known_home and not single_home and home:
            raise CapabilityError("scene_ambiguous", "HomeRelay did not identify the scene's home")
        if home and known_home and not same(known_home, home):
            if ids:
                raise CapabilityError("scene_ambiguous", "The scene ID belongs to another home")
            continue
        viable.append(row)
    if len(viable) > 1:
        raise CapabilityError("scene_ambiguous", "The Apple Home scene matches several scenes")
    return next(iter(viable), None)


@dataclass
class SceneTransition:
    rooms: set
    devices: set
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    ended_rooms: dict = field(default_factory=dict)
    skipped_devices: set = field(default_factory=set)
    fading_devices: set = field(default_factory=set)
    applied: set = field(default_factory=set)
    # Devices that failed or were unreachable: the run is partial.
    interrupted: set = field(default_factory=set)
    # Devices left alone on purpose (a person changed them, or a newer scene took
    # over). Not a failure: a routine's scene step still succeeds.
    yielded: set = field(default_factory=set)


@dataclass
class ActiveRoom:
    scene: str
    version: dict
    follows: bool
    next_at: float
    devices: set | None = None


class SceneEngine:
    def __init__(self, engine, *, sleep=asyncio.sleep):
        self.engine = engine
        self.sleep = sleep
        self.lock = asyncio.Lock()
        self.sync_lock = asyncio.Lock()
        self.transition = None
        self.active = {}
        self.manual_until = {}
        self.external = {}
        self.model_version = None
        self.sync_changed = True
        self.verify_sync = True
        self.next_sync = 0
        self.next_coverage = 0
        self.sync_problems = {}
        self.task = None

    @property
    def index(self):
        return self.engine.index

    @property
    def model(self):
        return self.engine.house.model

    def load(self, version):
        self.active = {
            room: active
            for room, active in self.active.items()
            if active.scene in self.model.get("scenes", {})
            and (
                not active.version.get("hash") or active.version["routine"] in self.engine.versions
            )
        }
        if version == self.model_version:
            return
        self.model_version = version
        self.sync_problems.clear()
        self.external.clear()
        self.invalidate_sync()

    def invalidate_sync(self):
        self.sync_changed = True
        self.verify_sync = True
        self.next_coverage = 0

    def variables_changed(self, changes):
        scenes = self.model.get("scenes", {})
        by = {scene.get("variants", {}).get("by") for scene in scenes.values()}
        for event in changes:
            if self.model["variables"].get(event["name"], {}).get("type") == "period":
                self.manual_until.clear()
            if event["name"] in by:
                self.sync_changed = True
                self.next_coverage = 0

    def elevation(self):
        evaluator = self.engine.evaluator
        return evaluator.elevation() if evaluator.location is not None else None

    def resolve(self, name, *, rooms=None):
        if name not in self.model.get("scenes", {}):
            raise CapabilityError("not_found", "No active engine scene by that name")
        return current_scene(
            self.model, name, self.index, self.engine.house.values(), self.elevation(), rooms=rooms
        )

    def sync_state(self, name):
        return json.loads(self.engine.store.meta(f"scene_sync:{name}", "{}"))

    def report(self, model, index, values, *, apple=(), runtime=False):
        elevation = self.elevation()
        gaps, uncovered, problems = coverage(model, index, values, elevation)
        rows = []
        for name, definition in model.get("scenes", {}).items():
            scene, variant, actions, notes, _, _ = current_scene(
                model, name, index, values, elevation
            )
            state = self.sync_state(name) if runtime else {}
            active_definition = self.model.get("scenes", {}).get(name, {})
            sync_problem = (
                self.sync_problems.get(name)
                if definition["sync_to_home"]
                and definition["label"] == active_definition.get("label")
                else None
            )
            if definition["sync_to_home"]:
                try:
                    self.sync_destination(model, name, index, apple)
                except CapabilityError as exc:
                    sync_problem = exc.code
            if sync_problem:
                problems.append(f"scenes.{name}.sync_to_home: {sync_problem}")
            suspended = runtime and self.sync_suspended(name)
            rows.append(
                {
                    "scene": name,
                    "label": definition["label"],
                    "variant": variant,
                    "actions": [
                        dict(action.public(), values=target)
                        for action in actions
                        if (target := eligible(action, index, scene))
                    ],
                    "notes": notes,
                    "coverage_gaps": gaps[name],
                    "adaptive": definition["adaptive"] or scene["adaptive"],
                    "active_rooms": [
                        {"home": room[0], "room": room[1], "following": active.follows}
                        for room, active in sorted(self.active.items())
                        if runtime and active.scene == name
                    ],
                    "manual_accessories": [
                        action.accessory_id
                        for action in actions
                        if runtime
                        and self.manual_until.get(action.accessory_id, 0) > self.engine.clock()
                    ],
                    "sync_to_home": definition["sync_to_home"],
                    "sync_suspended": suspended,
                    "last_sync": state.get("at")
                    if definition["label"] == state.get("label")
                    else None,
                    "sync_problem": sync_problem,
                }
            )
        return {"scenes": rows, "uncovered_lights": uncovered, "problems": problems}

    def observe_coverage(self):
        gaps, _, _ = coverage(self.model, self.index, self.engine.house.values(), self.elevation())
        issues = self.engine.issues
        now = self.engine.clock()
        with issues.db:
            old = {
                row["key"].split(":", 1)[1]
                for row in issues.db.execute(
                    "SELECT key FROM home_issues WHERE kind='scene_coverage' AND detected=1"
                )
            }
            for name, missing in gaps.items():
                label = self.model["scenes"][name]["label"]
                detail = ", ".join(dict.fromkeys(row["name"] for row in missing))
                issues.observe(
                    "scene_coverage",
                    name,
                    bool(missing),
                    now,
                    sanitize_text(f"{label} has scene coverage gaps", 250),
                    sanitize_text(detail, 400),
                )
            for removed in old - gaps.keys():
                issues.observe("scene_coverage", removed, False, now)

    def check_available(self):
        if not self.engine.index_ready:
            raise CapabilityError("home_unavailable", "HomeRelay inventory is unavailable")
        if self.engine.paused():
            raise CapabilityError("paused", "The routine engine is paused")

    def require_targets(self, version, aids):
        policy = self.engine.core.policy
        policy.require_scope(version["author"], "home:control")
        if "routines:run" in version["scopes"]:
            policy.require_scope(version["author"], "routines:run")
        if (version.get("approved_by") or "").endswith(" (low risk)") and any(
            not low_risk_accessory(self.index.accessories.get(aid, {})) for aid in aids
        ):
            raise CapabilityError("owner_required", "This scene needs an owner-approved routine")
        for aid in aids:
            policy.require_home("accessories", aid)

    def writer(self, name, author, *, interactive=False):
        return {
            "routine": name,
            "author": author,
            "scopes": ("home:control", "routines:run") if interactive else ("home:control",),
            "approved_by": "scene (low risk)",
        }

    def snapshot(self, name, actions, actor, routine):
        prior = {}
        for action in actions:
            aid = action.accessory_id
            device = self.index.accessories[aid]
            values = {}
            for key in LEVELS:
                char = scene_char(device, self.index, key)
                if key == "colorTemperature" and action.homekit_owned:
                    continue
                if char and (value := char.get("last_value", char.get("value"))) is not None:
                    if number(value) or type(value) is bool:
                        values[key] = {"id": char["id"], "value": value}
            prior[aid] = values
        return self.engine.journal.record(
            "scene_snapshot",
            scene=name,
            actor=actor,
            routine=routine,
            values=prior,
        )

    def previous(self, name, targets=None):
        row = self.engine.journal.scene_snapshot(name, self.engine.clock() - RESTORE_S, targets)
        if row is None:
            raise CapabilityError("not_found", "No scene snapshot from the past seven days")
        return row

    def record(
        self,
        name,
        mode,
        actor,
        variant,
        count,
        *,
        snapshot_id=None,
        routine=None,
        source=None,
        at=None,
        status="ok",
    ):
        return self.engine.journal.record(
            "scene",
            scene=name,
            mode=mode,
            actor=actor,
            variant=variant,
            device_count=count,
            snapshot_id=snapshot_id,
            routine=routine,
            source=source,
            at=at,
            status=status,
        )

    def resolve_run(self, name, rooms, only_on):
        if rooms is not None and (
            unknown := unknown_scene_rooms(self.model.get("scenes", {}), name, rooms)
        ):
            raise CapabilityError("invalid_scene", f"Scene '{name}' has no room '{unknown[0]}'")
        scene, variant, actions, _, _, problems = self.resolve(name, rooms=rooms)
        if problems:
            raise CapabilityError("invalid_scene", "; ".join(problems))
        writes = [
            (action, values)
            for action in actions
            if (values := eligible(action, self.index, scene, only_on=only_on))
        ]
        return scene, variant, actions, writes

    def matches(self, writes):
        return bool(writes) and all(
            self.index.accessories[action.accessory_id]["reachable"]
            and all(
                close_enough(key, self.current_value(action, key), value)
                for key, value in values.items()
            )
            for action, values in writes
        )

    async def run(
        self,
        name,
        client,
        ctx,
        *,
        rooms=None,
        only_on=False,
        toggle=False,
        undo=False,
        run=None,
        version=None,
    ):
        from .engine import StepFailed, Stop

        scoped = rooms is not None or only_on
        self.check_available()
        self.engine.core.policy.require_scope(client, "routines:run")
        self.engine.core.policy.require_scope(client, "home:control")
        if name not in self.model.get("scenes", {}):
            raise CapabilityError("not_found", "No active engine scene by that name")
        author = version or self.writer(name, client, interactive=True)
        if (transition := self.transition) is not None:
            if undo:
                targets = self.previous(name)["values"].keys() & self.index.accessories.keys()
            else:
                _, _, _, writes = self.resolve_run(name, rooms, only_on)
                targets = {action.accessory_id for action, _ in writes}
                if scoped and toggle and self.matches(writes):
                    targets &= self.previous(name, targets)["values"].keys()
            self.require_targets(author, targets)
            if scoped or undo:
                # Disjoint fades can finish while the new run waits for the lock.
                transition.skipped_devices.update(
                    targets & (transition.devices - transition.applied)
                )
                if transition.devices <= transition.skipped_devices:
                    transition.stop.set()
            else:
                transition.stop.set()
        async with self.lock:
            self.check_available()
            self.engine.expire_house()
            self.engine.core.policy.require_scope(client, "routines:run")
            routine = version["routine"] if version else None
            actor = f"routine:{routine}" if routine else f"app:{client}"
            run = run or {"run_id": ulid(self.engine.clock()), "scene_actor": True}
            if undo:
                _, variant, _, _, _, _ = self.resolve(name)
                return await self.restore(name, actor, variant, run, author, ctx, routine, "undo")
            scene, variant, actions, writes = self.resolve_run(name, rooms, only_on)
            aids = [action.accessory_id for action, _ in writes]
            if toggle and self.matches(writes):
                return await self.restore(
                    name,
                    actor,
                    variant,
                    run,
                    author,
                    ctx,
                    routine,
                    "toggle_restore",
                    targets=set(aids) if scoped else None,
                )
            self.require_targets(author, aids)
            snapshot_id = (
                self.snapshot(name, [action for action, _ in writes], actor, routine)
                if writes
                else None
            )
            touched_rooms = {action.room for action, _ in writes}
            for aid in aids:
                self.manual_until.pop(aid, None)
            # A new run replaces follow ownership as soon as it starts writing.
            for room in touched_rooms:
                self.active.pop(room, None)
            try:
                transition = await self.apply(writes, scene["fade_s"], run, author, ctx)
            except (CapabilityError, StepFailed, Stop, asyncio.CancelledError):
                self.record(
                    name,
                    "run",
                    actor,
                    variant,
                    len(aids),
                    snapshot_id=snapshot_id,
                    routine=routine,
                    status="failed",
                )
                raise
            if not transition.stop.is_set():
                followed = transition.applied - transition.interrupted - transition.yielded
                if scoped:
                    touched_rooms = {
                        action.room for action, _ in writes if action.accessory_id in followed
                    }
                self.mark_active(
                    name,
                    scene,
                    touched_rooms - transition.ended_rooms.keys(),
                    author,
                    devices=followed if scoped else None,
                )
            return self.finish_scene(
                name,
                "run",
                actor,
                variant,
                transition,
                aids,
                snapshot_id,
                routine,
                skipped={action.accessory_id for action in actions} - set(aids),
            )

    def current_value(self, action, key):
        char = self.index.chars[action.chars[key]]
        if key != "on" and char["value"] is None:
            power_char = power(self.index.accessories[action.accessory_id], self.index)
            if power_char and same(power_char["value"], False):
                return char.get("last_value")
        return char["value"]

    async def restore(
        self, name, actor, variant, run, version, ctx, routine, mode, *, targets=None
    ):
        from .engine import StepFailed, Stop

        snapshot = self.previous(name, targets)
        saved_values = snapshot["values"]
        if targets is not None:
            saved_values = {aid: saved for aid, saved in saved_values.items() if aid in targets}
        owners = homekit_overrides(self.model, name, self.index, self.engine.house.values())
        writes = []
        missing = []
        unavailable = set()
        for aid, saved in saved_values.items():
            device = self.index.accessories.get(aid)
            if not device:
                unavailable.add(aid)
            values, chars = {}, {}
            for key, entry in saved.items():
                char = self.index.chars.get(entry["id"])
                if not device or not char or char["accessory_id"] != aid or not char["writable"]:
                    missing.append(entry["id"])
                    continue
                if key == "colorTemperature" and (
                    aid in owners or homekit_adaptive(device, self.index, None)
                ):
                    continue
                values[key], chars[key] = entry["value"], entry["id"]
            if values:
                writes.append(
                    (
                        Action(
                            aid,
                            (device["home"], device["room"]),
                            self.index.label(aid),
                            values,
                            chars,
                        ),
                        values,
                    )
                )
        try:
            aids = [action.accessory_id for action, _ in writes]
            self.require_targets(version, aids)
            rooms = {action.room for action, _ in writes}
            # Undo restores the latest snapshot, which may be a scoped run's: end follow only
            # in the rooms it writes back.
            for room in rooms:
                self.active.pop(room, None)
            transition = await self.apply(writes, 0, run, version, ctx)
        except (CapabilityError, StepFailed, Stop, asyncio.CancelledError):
            self.record(
                name,
                mode,
                actor,
                variant,
                len(writes),
                snapshot_id=snapshot["id"],
                routine=routine,
                status="failed",
            )
            raise
        transition.interrupted.update(unavailable)
        return self.finish_scene(
            name,
            mode,
            actor,
            variant,
            transition,
            aids,
            snapshot["id"],
            routine,
            skipped=set(saved_values) - set(aids) - unavailable,
            missing=missing,
        )

    def finish_scene(
        self,
        name,
        mode,
        actor,
        variant,
        transition,
        aids,
        snapshot_id,
        routine,
        *,
        skipped,
        missing=(),
    ):
        from .engine import StepFailed

        status = "partial" if transition.interrupted else "ok"
        self.record(
            name,
            mode,
            actor,
            variant,
            len(aids),
            snapshot_id=snapshot_id,
            routine=routine,
            status=status,
        )
        result = {
            "status": status,
            "scene": name,
            "mode": mode,
            "snapshot_id": snapshot_id,
            "device_count": len(aids),
            "missing_characteristics": list(missing),
            "applied": sorted(transition.applied - transition.interrupted - transition.yielded),
            "skipped": sorted(set(skipped) | (transition.yielded - transition.interrupted)),
            "interrupted": sorted(transition.interrupted),
        }
        if routine is not None and result["interrupted"]:
            labels = ", ".join(self.index.label(aid) for aid in result["interrupted"])
            raise StepFailed(
                "scene_interrupted",
                f"Scene interrupted for {sanitize_text(labels, 300)}",
                output=result,
            )
        return result

    async def apply(self, writes, fade, run, version, ctx, *, following=None):
        transition = SceneTransition(
            {action.room for action, _ in writes}, {action.accessory_id for action, _ in writes}
        )
        self.transition = transition if fade else None
        try:
            await self.apply_writes(writes, fade, run, version, ctx, transition, following)
        finally:
            self.transition = None
        return transition

    async def fade_delay(self, delay, stop):
        if delay <= 0 or stop.is_set():
            return
        tasks = (asyncio.create_task(self.sleep(delay)), asyncio.create_task(stop.wait()))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def apply_writes(self, writes, fade, run, version, ctx, transition, following):
        from .engine import StepFailed

        model_version = self.model_version
        failures = {}

        async def write(action, values):
            aid = action.accessory_id
            if aid in failures:
                return False
            if (
                transition.stop.is_set()
                or aid in transition.skipped_devices
                or transition.ended_rooms.get(action.room, False)
            ):
                transition.yielded.add(aid)
                return False
            self.check_available()
            if self.model_version != model_version:
                raise CapabilityError("changed", "The house model changed during the scene")
            if following:
                if (
                    not self.engine.connected
                    or self.active.get(action.room) is not following
                    or not self.follows(action)
                ):
                    return False
                if following.version.get("hash") and version["routine"] not in self.engine.versions:
                    return False
            elif version.get("hash"):
                self.engine.check_switches(version)
            try:
                await self.engine.home_set(
                    run,
                    version,
                    {"device": {"id": aid}, "values": values, "characteristic_ids": action.chars},
                    ctx,
                )
            except StepFailed as exc:
                failures[aid] = exc.code
                return False
            return True

        fades = []
        for action, values in writes:
            aid = action.accessory_id
            target = values.get("brightness")
            char = self.index.chars.get(action.chars.get("brightness"), {})
            device = self.index.accessories.get(aid)
            if not device:
                failures[aid] = "device_not_found"
                continue
            power_char = power(device, self.index)
            off = power_char and same(power_char["value"], False)
            previous = self.current_value(action, "brightness") if target is not None else None
            if not (fade and not same(values.get("on"), False) and number(target)) or (
                off and not values.get("on")
            ):
                if await write(action, values):
                    transition.applied.add(aid)
                continue
            levels = {key: value for key, value in values.items() if key != "brightness"}
            budget = self.engine.write_headroom(aid) - len(levels)
            if budget < 1:
                failures[aid] = "rate_capped"
                continue

            pending_on = power_char["since_ms"] if off and values.get("on") else None
            transition.fading_devices.add(aid)

            # Stage the first level before power-on to avoid flashing at the
            # bulb's previous level. With one slot left, stage the final level.
            if off:
                start = level(min(1, target), char) if budget > 1 else target
                previous = target if start is None else start
                await write(action, {"brightness": previous})
                budget -= 1
            if not number(previous):
                if await write(action, values):
                    transition.applied.add(aid)
                continue
            if budget == 1 and not off:
                if await write(action, values):
                    transition.applied.add(aid)
                continue
            if levels:
                await write(action, levels)
            if previous == target or aid in failures:
                if aid not in failures and aid not in transition.interrupted:
                    transition.applied.add(aid)
                continue

            steps = min(budget, 5, max(3, round(fade)))
            points = []
            last = previous
            for step in range(1, steps + 1):
                brightness = (
                    target
                    if step == steps
                    else level(round(previous + (target - previous) * step / steps), char)
                )
                if step < steps and brightness == target:
                    continue
                if brightness is not None and brightness != last:
                    points.append((fade * step / steps, brightness))
                    last = brightness
            # While the write acknowledgement and SSE event race, an unchanged
            # starting power reading may still say off even after power-on.
            fades.extend((at, action, brightness, target, pending_on) for at, brightness in points)

        if fades:
            started = self.engine.clock()
            finished = set()
            for at, action, brightness, target, pending_on in sorted(
                fades, key=lambda item: item[0]
            ):
                await self.fade_delay(started + at - self.engine.clock(), transition.stop)
                if transition.stop.is_set():
                    break
                aid = action.accessory_id
                if (
                    aid in finished
                    or aid in failures
                    or aid in transition.interrupted
                    or aid in transition.yielded
                ):
                    continue
                if (
                    aid in transition.skipped_devices
                    or self.manual_until.get(aid, 0) > self.engine.clock()
                ):
                    transition.yielded.add(aid)
                    continue
                device = self.index.accessories.get(aid)
                state = power(device, self.index) if device else None
                if not device:
                    failures[aid] = "device_not_found"
                    continue
                if state and same(state["value"], False) and state["since_ms"] != pending_on:
                    transition.yielded.add(aid)  # someone turned it off mid-fade
                    continue
                if brightness != target and self.engine.write_headroom(aid) == 1:
                    brightness = target
                if await write(action, {"brightness": brightness}) and brightness == target:
                    finished.add(aid)
                    transition.applied.add(aid)
            if transition.stop.is_set():
                transition.yielded.update(
                    action.accessory_id
                    for _, action, _, _, _ in fades
                    if action.accessory_id not in finished
                )

        transition.interrupted.update(failures)
        transition.yielded.update(
            action.accessory_id
            for action, _ in writes
            if action.accessory_id in transition.skipped_devices
        )

    def mark_active(self, name, scene, rooms, version, *, devices=None):
        adaptive = self.model["scenes"].get(name, {}).get("adaptive", False) or scene["adaptive"]
        for room in rooms:
            self.active[room] = ActiveRoom(
                name, version, adaptive, self.engine.clock() + FOLLOW_S, devices
            )

    @staticmethod
    def is_light(device):
        return device["category"] == "lightbulb" or any(
            service["type"] == "lightbulb" for service in device["services"]
        )

    def room_off(self, room):
        reachable = [
            device
            for device in self.index.accessories.values()
            if device["reachable"] and (device["home"], device["room"]) == room
        ]
        fixtures = [device for device in reachable if self.is_light(device)] or [
            device for device in reachable if device["category"] in {"switch", "outlet", "fan"}
        ]
        states = [power(device, self.index) for device in fixtures]
        return bool(states) and all(char and same(char["value"], False) for char in states)

    def follows(self, action):
        device = self.index.accessories.get(action.accessory_id)
        if (
            not device
            or not device["reachable"]
            or not self.is_light(device)
            or self.manual_until.get(action.accessory_id, 0) > self.engine.clock()
        ):
            return False
        char = power(device, self.index)
        return bool(char and same(char["value"], True))

    def end_rooms(self, rooms, *, accessory_id=None):
        for room in rooms:
            self.active.pop(room, None)
            transition = self.transition
            if not transition or room not in transition.rooms:
                continue
            if accessory_id is None:
                transition.ended_rooms[room] = True
            else:
                transition.ended_rooms.setdefault(room, False)
                transition.skipped_devices.add(accessory_id)

    def observed(self, event, changes, at, seq):
        cid = event.get("characteristicId")
        char = self.index.chars.get(cid)
        origin = event.get("origin")
        if not char or origin == "sample":
            return
        aid = char["accessory_id"]
        device = self.index.accessories[aid]
        room = (device["home"], device["room"])
        cause = event.get("cause") or ""
        internal = isinstance(cause, str) and cause.startswith("scene:")
        is_power = char["type"] in ("on", "active")
        power_char = power(device, self.index)
        off = power_char and same(power_char["value"], False)
        outside_change = manual(self.engine.journal.actor(event)[0])
        if is_power and off:
            self.manual_until.pop(aid, None)
            if self.transition and aid in self.transition.fading_devices:
                self.transition.skipped_devices.add(aid)
        if origin == "scene":
            if (
                not internal
                and event.get("_write_attribution") != "inferred"
                and not self.external_run(event, cid, aid, at, seq)
            ):
                self.end_rooms({room})
                if outside_change and self.is_light(device) and not off:
                    self.manual_until[aid] = at + MANUAL_S
        elif (
            outside_change
            and char["writable"]
            and (is_power or not off)
            and any(change[0] == "value" for change in changes)
        ):
            self.end_rooms({room}, accessory_id=aid)
            if self.is_light(device) and not off:
                self.manual_until[aid] = at + MANUAL_S
        if is_power and off and self.room_off(room):
            self.active.pop(room, None)

    def external_run(self, event, cid, aid, at, seq):
        label = event.get("scene")
        cause = event.get("cause")
        if not isinstance(label, str) or not self.model_version:
            return False
        if isinstance(cause, str) and cause.startswith(("routine:", "scene:", "apple-scene:")):
            return False
        for name, definition in self.model.get("scenes", {}).items():
            if not definition["sync_to_home"] or self.sync_suspended(name):
                continue
            state = self.sync_state(name)
            targets = state.get("targets", [])
            if (
                state.get("label") == definition["label"]
                and aid in targets
                and any(same(state.get(key), label) for key in ("label", "apple_name", "id"))
            ):
                break
        else:
            return False
        scene, _, _, _, _, _ = self.resolve(name)
        home = self.index.accessories[aid]["home"]
        key = (name, home)
        previous_at, previous_cause, seen = self.external.get(key, (float("-inf"), None, set()))
        if 0 <= at - previous_at < 2 and cause == previous_cause and cid not in seen:
            seen.add(cid)
            return True
        self.external[key] = (at, cause, {cid})
        source = f"scene:{self.engine.stream_store}:{seq}" if seq is not None else None
        if source and self.engine.journal.has_source(source):
            return True
        writer = self.writer(name, self.model_version["author"])
        rooms = {
            (device["home"], device["room"])
            for target in targets
            if (device := self.index.accessories.get(target)) and device["home"] == home
        }
        self.end_rooms(rooms)
        self.mark_active(name, scene, rooms, writer)
        self.record(name, "run", "outside", state["variant"], len(targets), source=source, at=at)
        return True

    async def follow(self, now):
        from .engine import StepFailed, Stop

        if self.lock.locked() or not self.active:
            return
        async with self.lock:
            self.manual_until = {
                aid: until for aid, until in self.manual_until.items() if until > now
            }
            for room, active in list(self.active.items()):
                if self.room_off(room) or (
                    active.version.get("hash")
                    and active.version["routine"] not in self.engine.versions
                ):
                    self.active.pop(room, None)
                    continue
                if active.next_at > now:
                    continue
                active.next_at = now + FOLLOW_S
                scene, _, actions, _, _, _ = self.resolve(active.scene)
                writes = []
                active.follows = self.model["scenes"][active.scene]["adaptive"] or scene["adaptive"]
                if not active.follows:
                    continue
                for action in actions:
                    if (
                        action.room != room
                        or (
                            active.devices is not None and action.accessory_id not in active.devices
                        )
                        or not self.follows(action)
                    ):
                        continue
                    values = {}
                    for key in action.adaptive & THRESHOLD.keys():
                        old = self.index.chars[action.chars[key]]["value"]
                        target = action.values[key]
                        if number(old) and abs(target - old) >= THRESHOLD[key]:
                            values[key] = target
                    if values:
                        writes.append((action, values))
                if not writes:
                    continue
                try:
                    self.require_targets(
                        active.version, [action.accessory_id for action, _ in writes]
                    )
                    run = {"run_id": ulid(now), "scene_actor": True}
                    transition = await self.apply(
                        writes, 2, run, active.version, Execution.new("routine"), following=active
                    )
                    if transition and transition.stop.is_set():
                        break
                except (CapabilityError, StepFailed, Stop):
                    continue

    def sync_suspended(self, name):
        if not self.model_version:
            return False
        held = self.engine.store.meta(f"scene_sync_hold:{name}")
        return held == self.model_token()

    def model_token(self):
        return json.dumps([self.model_version["hash"], self.model_version["approved_at"]])

    def apple_actions(self, existing, index):
        if not isinstance(existing.get("id"), str) or not existing["id"]:
            raise CapabilityError("scene_opaque", "The Apple Home scene has no stable ID")
        if existing.get("kind") != "user":
            raise CapabilityError("owner_required", "Only user-defined Apple Home scenes can sync")
        if not isinstance(actions := existing.get("actions"), list):
            raise CapabilityError("scene_opaque", "HomeRelay did not expose the scene actions")

        values, payload = {}, {}
        policy = self.engine.core.policy
        for action in actions:
            ref = action.get("characteristic") if isinstance(action, dict) else None
            aid = ref.get("accessoryId") if isinstance(ref, dict) else scene_action_target(action)
            if isinstance(aid, str) and aid:
                if not low_risk_accessory(index.accessories.get(aid, {})):
                    raise CapabilityError(
                        "owner_required", "The Apple Home scene has a higher-risk target"
                    )
                try:
                    policy.require_home("accessories", aid)
                except CapabilityError:
                    raise CapabilityError(
                        "owner_required",
                        "The Apple Home scene has a target outside the Home allowlist",
                    ) from None
            cid = ref.get("id") if isinstance(ref, dict) else None
            if (
                not isinstance(aid, str)
                or not aid
                or scene_action_target(action) != aid
                or not isinstance(cid, str)
                or not cid
                or cid in values
                or action.get("type") != "characteristicWrite"
                or not (
                    type(action.get("targetValue")) is bool
                    or number(action.get("targetValue"))
                    or isinstance(action.get("targetValue"), str)
                )
            ):
                raise CapabilityError(
                    "scene_opaque", "The Apple Home scene has an action that cannot be backed up"
                )
            values[cid] = action["targetValue"]
            payload.setdefault(aid, {})[cid] = action["targetValue"]
        return values, [{"accessoryId": aid, "values": fields} for aid, fields in payload.items()]

    def sync_destination(self, model, name, index, apple):
        targets = scene_targets(model, name, index)
        if any(not low_risk_accessory(index.accessories[aid]) for aid in targets):
            raise CapabilityError("owner_required", "Only low-risk scenes can sync to Apple Home")
        homes = {index.accessories[aid]["home"] for aid in targets} - {""}
        if len(homes) > 1:
            raise CapabilityError("scene_ambiguous", "An Apple Home scene must belong to one home")
        home = next(iter(homes), None)
        known_homes = {
            row["home"].casefold()
            for row in (*index.accessories.values(), *apple)
            if isinstance(row.get("home"), str) and row["home"]
        }
        ref = model["scenes"][name]["label"]
        existing = apple_scene(apple, ref, home, single_home=len(known_homes) <= 1)
        policy = self.engine.core.policy
        if existing is None:
            # Before creation the label is the only stable policy reference.
            policy.require_home("scenes", ref)
            return None, home, None
        old, _ = self.apple_actions(existing, index)
        policy.require_home("scenes", existing["id"])
        return existing, home or existing.get("home"), old

    async def sync(self, now):
        async with self.sync_lock:
            names = [
                name
                for name, scene in self.model.get("scenes", {}).items()
                if scene["sync_to_home"] and not self.sync_suspended(name)
            ]
            if not names:
                self.sync_changed = self.verify_sync = False
                return
            version = self.model_version
            verify = self.verify_sync
            if not (self.sync_changed or now >= self.next_sync):
                return
            self.sync_changed = self.verify_sync = False
            self.next_sync = now + SYNC_S
            try:
                apple = await self.engine.core.backends.home_scenes()
            except CapabilityError as exc:
                if self.model_version == version:
                    self.sync_problems.update(dict.fromkeys(names, exc.code))
                    self.next_sync = now + SYNC_RETRY_S
                    self.verify_sync |= verify
                return
            for name in names:
                if version != self.model_version or not self.engine.connected:
                    return
                if not verify and self.sync_problems.get(name) == "scene_protected":
                    continue
                try:
                    await self.sync_one(name, apple, now)
                except CapabilityError as exc:
                    self.sync_problems[name] = exc.code
                else:
                    self.sync_problems.pop(name, None)

    async def sync_one(self, name, apple, now):
        definition = self.model["scenes"][name]
        label = definition["label"]
        scene, variant, actions, _, _, problems = self.resolve(name)
        if problems:
            raise CapabilityError("invalid_scene", "Scene inventory has unresolved references")
        existing, home, old = self.sync_destination(self.model, name, self.index, apple)
        writer = self.writer(name, self.model_version["author"])
        self.require_targets(writer, [action.accessory_id for action in actions])
        wanted, payload = {}, []
        for action in actions:
            target = eligible(action, self.index, scene)
            if target:
                values = {}
                for key, value in target.items():
                    cid = action.chars[key]
                    wanted[cid] = value
                    # Pin duplicates to the exact service selected by the engine.
                    device = self.index.accessories[action.accessory_id]
                    kind = self.index.chars[cid]["type"]
                    duplicates = sum(
                        self.index.chars[c]["type"] == kind for c in device["char_ids"]
                    )
                    values[cid if duplicates > 1 else kind] = value
                payload.append({"accessoryId": action.accessory_id, "values": values})
        before = self.sync_state(name)
        targets = [action["accessoryId"] for action in payload]
        synced_at = datetime.fromtimestamp(now, UTC).isoformat()
        if (
            old is not None
            and old.keys() == wanted.keys()
            and all(same(old[key], v) for key, v in wanted.items())
        ):
            receipt = existing
            if before.get("id") == receipt["id"] and before.get("label") == label:
                synced_at = before["at"]
                if (
                    before.get("variant") == variant
                    and before.get("targets") == targets
                    and before.get("apple_name") == receipt.get("name")
                ):
                    return
        else:
            if existing:
                self.engine.journal.record(
                    "scene_sync_backup",
                    source=f"scene_sync_backup:{existing['id']}",
                    scene=name,
                    label=existing.get("name") or label,
                    scene_id=existing["id"],
                    actions=existing["actions"],
                )
            receipt = await self.engine.core.backends.home_put_scene(
                existing["id"] if existing else label,
                payload,
                home=home,
                create=existing is None,
            )
            self.check_scene_receipt(receipt, existing["id"] if existing else None)
        self.engine.store.set_meta(
            f"scene_sync:{name}",
            json.dumps(
                {
                    "id": receipt["id"],
                    "label": label,
                    "apple_name": receipt.get("name"),
                    "at": synced_at,
                    "variant": variant,
                    "targets": targets,
                }
            ),
        )

    @staticmethod
    def check_scene_receipt(receipt, expected=None):
        if (
            not isinstance(receipt, dict)
            or not isinstance(receipt.get("id"), str)
            or not receipt["id"]
            or (expected and not same(expected, receipt["id"]))
        ):
            raise CapabilityError("backend_invalid", "home: invalid scene edit receipt")

    async def restore_sync(self, ref, client):
        policy = self.engine.core.policy
        policy.require_scope(client, "routines:run")
        policy.require_scope(client, "home:control")
        async with self.sync_lock:
            if not self.engine.index_ready:
                raise CapabilityError("home_unavailable", "HomeRelay inventory is unavailable")
            token = self.model_token() if self.model_version else None
            scenes = self.model.get("scenes", {})
            matches = []
            for name, definition in scenes.items():
                if not definition["sync_to_home"]:
                    continue
                state = self.sync_state(name)
                aliases = (name, definition["label"], state.get("apple_name"), state.get("id"))
                if any(same(value, ref) for value in aliases):
                    matches.append(name)
            if not matches:
                raise CapabilityError("not_found", "No matching sync-enabled engine scene")
            if len(matches) != 1:
                raise CapabilityError("scene_ambiguous", "Use a unique engine scene ID")
            name = matches[0]
            apple = await self.engine.core.backends.home_scenes()
            if not self.model_version or self.model_token() != token:
                raise CapabilityError("changed", "The house model changed during scene restore")
            state = self.sync_state(name)
            if state.get("id") and state.get("label") == scenes[name]["label"]:
                existing = apple_scene(apple, state["id"], None, single_home=False)
                if not existing or not same(existing.get("id"), state["id"]):
                    raise CapabilityError("not_found", "The backed-up Apple Home scene is missing")
                self.apple_actions(existing, self.index)
                policy.require_home("scenes", existing["id"])
                home = existing.get("home")
            else:
                existing, home, _ = self.sync_destination(self.model, name, self.index, apple)
            backup = self.engine.journal.scene_sync_backup(existing["id"]) if existing else None
            if not backup:
                raise CapabilityError("not_found", "No backup for the Apple Home scene")
            _, payload = self.apple_actions(
                {"id": backup["scene_id"], "kind": "user", "actions": backup["actions"]},
                self.index,
            )
            # Persist before the edit so a failed or interrupted restore can be
            # retried without periodic sync replacing the scene in the meantime.
            self.engine.store.set_meta(f"scene_sync_hold:{name}", token)
            receipt = await self.engine.core.backends.home_put_scene(
                existing["id"],
                payload,
                home=home,
                create=False,
            )
            self.check_scene_receipt(receipt, existing["id"])
            self.sync_problems.pop(name, None)
            self.end_rooms({room for room, active in self.active.items() if active.scene == name})
            return {
                "status": "ok",
                "scene": name,
                "scene_id": existing["id"],
                "backup_id": backup["id"],
                "sync_suspended": True,
            }

    async def tick(self):
        if not (self.engine.connected and self.engine.index_ready):
            return
        now = self.engine.clock()
        if now >= self.next_coverage:
            try:
                with journal_guard("scan scene coverage"):
                    self.observe_coverage()
            finally:
                self.next_coverage = now + FOLLOW_S
        if not self.engine.paused():
            await self.follow(now)
        if self.model_version:
            await self.sync(now)
