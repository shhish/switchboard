"""Engine scenes through fake HomeRelay HTTP and the Switchboard registry."""

import asyncio
import json
from datetime import UTC, datetime

import pytest
from aiohttp import StreamReader, web

from switchboard.core import Core
from switchboard.errors import CapabilityError
from switchboard.routines.engine import WRITES_PER_MINUTE, RoutineEngine
from switchboard.routines.language import RoutineError, parse
from switchboard.routines.model import parse_model
from switchboard.routines.risk import assess_risk, scene_targets
from switchboard.routines.scene_engine import FOLLOW_S, SYNC_RETRY_S
from switchboard.routines.scene_model import dusk, level

from .conftest import change_policy, running_app
from .test_routines import FakeHomeRelay, accessory, char, until

MODEL = """
model: house.model
variables:
  time_of_day:
    label: Time of day
    type: period
    values: [Day, Night]
    schedule:
      - {value: Day, start: {at: "07:00"}}
      - {value: Night, start: {at: "22:00"}}
  night_level: {label: Night level, type: setting, unit: percent, value: 20}
scenes:
  evening:
    label: Evening
    sync_to_home: true
    adaptive: true
    rooms:
      Hall:
        default:
          on: true
          brightness: {curve: dusk, from: 70, to: 40}
          colorTemperature: {curve: dusk, from: 300, to: 400}
        lights:
          Hall/Switch: {on: false}
          Spare: skip
    variants:
      by: time_of_day
      Night: {use: night}
  night:
    label: Night look
    rooms:
      Hall:
        default: {on: true, brightness: {var: night_level}}
        lights:
          Spare: skip
  dim:
    label: Dim
    rooms:
      Hall:
        default: {brightness: 35}
        lights:
          Spare: skip
"""
ROUTINE = """
routine: home.lights
triggers: [manual]
steps:
  - scene.run: {scene: evening}
"""
TWO_ROOMS = MODEL.replace(
    "    variants:\n",
    "      Office: {default: {on: true, brightness: {curve: dusk, from: 60, to: 30}}}\n"
    "    variants:\n",
    1,
)


class Clock:
    def __init__(self):
        self.at = datetime(2026, 1, 1, 12, tzinfo=UTC).timestamp()
        self.sleeps = []

    def __call__(self):
        return self.at

    async def sleep(self, delay):
        self.sleeps.append(delay)
        self.at += delay

    def advance(self, seconds):
        self.at += seconds


class SceneRelay(FakeHomeRelay):
    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.scene_requests = []
        self.protected = set()
        self.scene_errors = {}
        self.scene_error_first_read = None
        self.failed_writes = set()
        self.emit_scene_runs = False
        self.inventory_override = None
        self.rows[1]["services"][0]["characteristics"].append(
            char("c-temp", "colorTemperature", 260, True)
        )
        self.rows.extend(
            [
                light("adaptive", "Adaptive", "Hall", on=True, brightness=50, homekit=True),
                light("spare", "Spare", "Hall"),
                light("other", "Unused", "Office"),
                accessory(
                    "sw",
                    "Switch",
                    "Hall",
                    "switch",
                    [service("switch", [char("sw-on", "on", True, True)])],
                ),
            ]
        )
        self.scenes = [
            {"id": "apple-1", "name": "Evening", "home": "Home", "kind": "user", "actions": []}
        ]

    def characteristic(self, cid):
        return next(
            c
            for row in self.rows
            for s in row["services"]
            for c in s["characteristics"]
            if c["id"] == cid
        )

    def update(self, cid, value, **event):
        self.characteristic(cid)["value"] = value
        self.push(cid, value, ts=datetime.fromtimestamp(self.clock(), UTC).isoformat(), **event)

    def app(self):
        app = super().app()

        @web.middleware
        async def writes(request, handler):
            if request.path.startswith("/api/v1/characteristics/") and request.method == "PUT":
                assert request.headers["Authorization"] == "Bearer fake-control"
                cid = request.match_info["cid"]
                if cid in self.failed_writes:
                    return web.json_response({"error": {"code": "device_failed"}}, status=502)
                body = await request.json()
                self.update(
                    cid,
                    body["value"],
                    origin="write",
                    by="switchboard-control",
                    cause=request.headers.get("X-HomeRelay-Cause"),
                )
            if self.emit_scene_runs and request.path.endswith("/run"):
                sid = request.match_info["sid"]
                scene = next(row for row in self.scenes if row["id"] == sid)
                for action in scene.get("actions", []):
                    self.update(
                        action["characteristic"]["id"],
                        action["targetValue"],
                        origin="scene",
                        scene=scene["name"],
                        cause=request.headers.get("X-HomeRelay-Cause"),
                    )
            return await handler(request)

        app.middlewares.append(writes)

        async def put_scene(request):
            assert request.headers["Authorization"] == "Bearer fake-control"
            label = request.match_info["label"]
            data = await request.json()
            self.scene_requests.append(("PUT", label, dict(request.query), data))
            if label in self.protected:
                return web.json_response(
                    {"error": {"code": "scene_protected", "message": "private"}}, status=403
                )
            if label in self.scene_errors:
                status, code = self.scene_errors[label]
                if self.scene_error_first_read is not None:
                    response = web.StreamResponse(status=status)
                    await response.prepare(request)
                    await response.write(b'{"error":')
                    await self.scene_error_first_read.wait()
                    await response.write(json.dumps({"code": code, "message": "secret"}).encode())
                    await response.write_eof(b"}")
                    return response
                return web.json_response(
                    {"error": {"code": code, "message": "secret"}}, status=status
                )
            scene = next((row for row in self.scenes if label in (row["name"], row["id"])), None)
            if scene is None:
                if not data["create"]:
                    raise web.HTTPNotFound()
                scene = {"id": f"created-{label}", "name": label, "home": "Home", "kind": "user"}
                self.scenes.append(scene)
            scene["actions"] = []
            for action in data["actions"]:
                aid = action["accessoryId"]
                for key, value in action["values"].items():
                    characteristic = next(
                        c
                        for s in self.row(aid)["services"]
                        for c in s["characteristics"]
                        if key in (c["type"], c["id"])
                    )
                    scene["actions"].append(
                        {
                            "type": "characteristicWrite",
                            "targetValue": value,
                            "characteristic": {
                                "id": characteristic["id"],
                                "accessoryId": aid,
                                "type": characteristic["type"],
                            },
                        }
                    )
            return web.json_response(scene)

        async def delete_scene(request):
            assert request.headers["Authorization"] == "Bearer fake-control"
            sid = request.match_info["label"]
            self.scene_requests.append(("DELETE", sid))
            self.scenes = [row for row in self.scenes if row["id"] != sid]
            return web.Response(status=204)

        async def rooms(request):
            return web.json_response(
                [{"name": name} for name in ("Hall", "Office", "Empty", "Garage")]
            )

        async def snapshot(request):
            if self.inventory_override is not None:
                return web.json_response(self.inventory_override)
            return web.json_response(
                [
                    {
                        "id": "home-id",
                        "name": "Home",
                        "accessories": self.rows,
                        "rooms": [{"id": "room-hall", "name": "Hall"}],
                        "scenes": self.scenes,
                    }
                ]
            )

        app.router.add_put("/api/v1/scenes/{label}", put_scene)
        app.router.add_delete("/api/v1/scenes/{label}", delete_scene)
        app.router.add_get("/api/v1/rooms", rooms)
        app.router.add_get("/api/v1/snapshot", snapshot)
        return app


def service(kind, characteristics):
    return {"type": kind, "primary": True, "characteristics": characteristics}


def light(aid, name, room, *, on=False, brightness=10, homekit=False):
    chars = [
        char(f"{aid}-on", "on", on, True),
        char(f"{aid}-brightness", "brightness", brightness, True),
        char(f"{aid}-temperature", "colorTemperature", 260, True),
    ]
    if homekit:
        chars.append(char(f"{aid}-transition", "custom.00000143", None))
    return accessory(aid, name, room, "lightbulb", [service("lightbulb", chars)])


@pytest.fixture
async def scene_home(config, monkeypatch):
    clock = Clock()
    relay = SceneRelay(clock)
    read = config.config_dir / "read.token"
    control = config.config_dir / "control.token"
    for file, token in ((read, "fake-read"), (control, "fake-control")):
        file.write_text(token)
        file.chmod(0o600)

    def permissions(policy):
        policy["allowlists"]["home"] = {"allow_all_safe": True}
        agent = [
            "home:read",
            "home:control",
            "routines:read",
            "routines:run",
            "routines:propose",
            "routines:activate",
        ]
        policy["clients"]["claude"]["scopes"] = agent
        policy["clients"]["owner"]["scopes"] = agent + ["routines:approve", "routines:disable"]
        policy["clients"]["dot"]["scopes"] = ["home:read"]
        policy["clients"]["agy"]["scopes"] = ["routines:run"]

    change_policy(config, permissions)
    async with running_app(relay.app()) as url:
        config.backends["home"].update(
            url=url + "/api/v1", token_file=str(read), control_token_file=str(control)
        )
        core = Core(config)
        core.routines = RoutineEngine(core, clock)
        core.routines.zone = UTC
        core.routines.evaluator.zone = UTC
        core.routines.scene_engine.sleep = clock.sleep
        await core.start()
        await until(lambda: core.routines.connected and core.routines.index_ready)
        # Drive periodic work explicitly. Production scheduling on activation and
        # variable events remains enabled.
        monkeypatch.setattr(core.routines, "learning_tick", noop)
        try:
            yield core, relay, clock
        finally:
            await core.close()


async def noop():
    pass


async def activate_model(core, source=MODEL):
    proposed = await core.call("claude", "home_model_propose", {"yaml": source})
    assert proposed["status"] == "proposed", proposed
    result = await core.call(
        "claude", "routines_activate", {"routine": "house.model", "hash": proposed["hash"]}
    )
    assert result["status"] == "approved", result
    task = core.routines.scene_engine.task
    if task:
        await task
    return proposed


async def set_var(core, name, value):
    result = await core.call("claude", "home_variable_set", {"name": name, "value": value})
    assert result["status"] == "ok", result.get("error")


def actions_by_id(report, name):
    scene = next(row for row in report["scenes"] if row["scene"] == name)
    return scene, {action["accessory_id"]: action["values"] for action in scene["actions"]}


def journal(core, *kinds):
    return core.routines.journal.list(since=0, until=core.routines.clock() + 1, kinds=kinds)[0]


@pytest.mark.parametrize(
    ("elevation", "expected"), [(10, 70), (6, 70), (0, 55), (-6, 40), (-10, 40)]
)
def test_dusk_curve(elevation, expected):
    assert dusk(elevation, 70, 40) == expected


def test_scene_values_match_relay_characteristic_formats():
    assert level(37.5, {"type": "brightness", "format": "int"}) == 38
    assert level(73, {"type": "brightness", "min": 10, "max": 70, "step": 5}) == 70
    assert level(2, {"type": "active", "format": "uint8", "validValues": [0, 1]}) is None


def test_scene_parse_collects_problems_and_rejects_cycles():
    broken = """
model: house.model
scenes:
  first:
    label: First
    adaptive: perhaps
    fade: 15s
    rooms:
      Hall:
        default: {brightness: 120, saturation: {curve: moon, from: -2, to: 2}, on: 1}
    variants: {by: missing, Late: {use: absent}}
"""
    with pytest.raises(RoutineError) as exc:
        parse_model(broken)
    assert all(
        any(field in problem for problem in exc.value.problems)
        for field in (
            "adaptive",
            "fade",
            "brightness",
            "saturation.curve",
            "saturation.from",
            "default.on",
            "variants.by",
            "unknown scene",
        )
    )
    with pytest.raises(RoutineError, match="cycle"):
        parse_model(MODEL.replace("Night: {use: night}", "Night: {use: evening}"))
    with pytest.raises(RoutineError, match="toggle"):
        parse(ROUTINE.replace("scene: evening", "scene: evening, toggle: later"))


async def test_plan_defaults_overrides_variants_and_inventory_problems(scene_home):
    core, _, _ = scene_home
    result = await core.call("claude", "home_model_plan", {"yaml": MODEL})
    assert result["status"] == "ok", result.get("error")
    _, actions = actions_by_id(result["plan"], "evening")
    assert actions["light-1"] == {"on": True, "brightness": 70, "colorTemperature": 300}
    assert actions["adaptive"] == {"on": True, "brightness": 70}
    assert actions["sw"] == {"on": False}
    assert "spare" not in actions
    night, night_actions = actions_by_id(result["plan"], "night")
    assert any("Switch: brightness is unsupported" in note for note in night["notes"])
    assert {row["accessory_id"] for row in result["plan"]["uncovered_lights"]} == {"other", "spare"}
    assert night_actions["light-1"]["brightness"] == 20
    assert {
        row["accessory_id"] for row in actions_by_id(result["plan"], "dim")[0]["coverage_gaps"]
    } == {"sw"}
    bad = MODEL.replace("Hall/Switch:", "Missing:").replace("      Hall:", "      Attic:", 1)
    result = await core.call("claude", "home_model_plan", {"yaml": bad})
    assert result["error"]["code"] == "invalid_model"
    assert all(word in result["error"]["message"] for word in ("Attic", "Missing", "Spare"))


async def test_coverage_issue_opens_and_resolves(scene_home):
    core, _, _ = scene_home
    await activate_model(core)
    issues = (await core.call("dot", "home_issues", {}))["issues"]
    rows = [issue for issue in issues if issue["kind"] == "scene_coverage"]
    assert len(rows) == 1
    assert rows[0]["status"] == "open" and rows[0]["severity"] == "low"
    assert rows[0]["key"] == "scene_coverage:dim"
    await activate_model(
        core, MODEL.replace("default: {brightness: 35}", "default: {on: true, brightness: 35}")
    )
    issues = (await core.call("dot", "home_issues", {}))["issues"]
    row = next(issue for issue in issues if issue["id"] == rows[0]["id"])
    assert row["status"] == "resolved"


async def test_scene_run_toggle_undo_and_durable_snapshot(scene_home):
    core, relay, clock = scene_home
    await activate_model(core)
    relay.update("c-temp", None, origin="notification")
    await until(lambda: core.routines.index.chars["c-temp"]["value"] is None)
    result = await core.call("claude", "home_scene_run", {"scene": "evening"})
    assert result["status"] == "ok", result.get("error")
    assert result["device_count"] == 3
    assert result["mode"] == "run"
    snapshot = journal(core, "scene_snapshot")[0]
    assert snapshot["id"] == result["snapshot_id"]
    assert snapshot["values"]["light-1"]["on"]["value"] is False
    assert snapshot["values"]["light-1"]["brightness"]["value"] == 10
    assert snapshot["values"]["light-1"]["colorTemperature"]["value"] == 260
    assert "colorTemperature" not in snapshot["values"]["adaptive"]
    await until(lambda: core.routines.index.chars["c-bri"]["value"] == 70)
    relay.update("c-bri", 66, via="outside")
    relay.update("c-temp", 312, via="outside")
    await until(lambda: core.routines.index.chars["c-temp"]["value"] == 312)
    result = await core.call("claude", "home_scene_run", {"scene": "evening", "toggle": True})
    assert result["mode"] == "toggle_restore", result
    await until(lambda: core.routines.index.chars["c-on"]["value"] is False)
    assert relay.characteristic("c-bri")["value"] == 10
    assert relay.characteristic("c-temp")["value"] == 260

    # Recreate the engine using the same database, with no active-room memory.
    await core.routines.close()
    core.routines = RoutineEngine(core, clock)
    core.routines.load_versions()
    await core.routines.refresh_index()
    result = await core.call("claude", "home_scene_undo", {"scene": "evening"})
    assert result["snapshot_id"] == snapshot["id"], result
    assert [entry["mode"] for entry in journal(core, "scene")] == ["undo", "toggle_restore", "run"]
    assert all(entry["actor"] == "app:claude" for entry in journal(core, "scene"))
    clock.advance(7 * 86400 + 1)
    core.routines.journal.compact(clock())
    assert journal(core, "scene_snapshot") == []
    assert (await core.call("claude", "home_scene_undo", {"scene": "evening"}))["error"][
        "code"
    ] == "not_found"


async def test_partial_scene_write_leaves_an_undo_snapshot(scene_home):
    core, relay, _ = scene_home
    await activate_model(core)
    relay.failed_writes.add("c-bri")
    result = await core.call("claude", "home_scene_run", {"scene": "evening"})
    assert result["status"] == "partial"
    assert result["interrupted"] == ["light-1"]
    assert relay.characteristic("c-bri")["value"] == 10
    assert relay.characteristic("adaptive-brightness")["value"] == 70
    assert relay.characteristic("sw-on")["value"] is False
    assert journal(core, "scene")[0]["status"] == "partial"
    assert journal(core, "scene_snapshot")[0]["values"]["sw"]["on"]["value"] is True

    relay.failed_writes.clear()
    result = await core.call("claude", "home_scene_undo", {"scene": "evening"})
    assert result["status"] == "ok", result.get("error")
    assert relay.characteristic("adaptive-brightness")["value"] == 50
    assert relay.characteristic("sw-on")["value"] is True


async def test_fade_steps_and_only_if_on(scene_home):
    core, relay, clock = scene_home
    await activate_model(
        core,
        MODEL.replace(
            "    adaptive: true", "    adaptive: true\n    fade: 8s\n    only_if_on: true"
        ),
    )
    start = clock()
    result = await core.call("claude", "home_scene_run", {"scene": "evening"})
    assert result["status"] == "ok", result.get("error")
    assert result["device_count"] == 1
    assert result["applied"] == ["adaptive"]
    assert result["skipped"] == ["light-1", "sw"]
    assert result["interrupted"] == []
    assert [body["value"] for _, cid, body, _ in relay.writes if cid == "adaptive-brightness"] == [
        54,
        58,
        62,
        66,
        70,
    ]
    assert all(cid == "adaptive-brightness" for _, cid, _, _ in relay.writes)
    assert clock.sleeps == pytest.approx([1.6] * 5, abs=1e-6)
    assert clock() - start == 8


async def test_workflow_risk_loop_guard_and_scopes(scene_home):
    core, relay, _ = scene_home
    await activate_model(core)
    proposed = await core.call("claude", "routines_propose", {"yaml": ROUTINE})
    assert proposed["risk"]["level"] == "low", proposed
    assert set(proposed["scopes"]) == {"routines:run", "home:control"}
    result = await core.call(
        "claude", "routines_activate", {"routine": proposed["routine"], "hash": proposed["hash"]}
    )
    assert result["status"] == "approved", result
    result = await core.call("claude", "routines_run", {"routine": "home.lights"})
    run_id = result["run_id"]
    await until(lambda: core.routines.store.run(run_id)["status"] == "succeeded")
    assert all(cause == f"routine:{run_id}" for _, _, _, cause in relay.writes)
    assert journal(core, "scene")[0]["actor"] == "routine:home.lights"
    assert (await core.call("dot", "home_scene_run", {"scene": "evening"}))["error"][
        "code"
    ] == "scope_denied"
    assert (await core.call("agy", "home_scene_run", {"scene": "evening"}))["error"][
        "code"
    ] == "scope_denied"
    assert (await core.call("dot", "home_scene_undo", {"scene": "evening"}))["error"][
        "code"
    ] == "scope_denied"
    assert (await core.call("agy", "home_scenes", {}))["error"]["code"] == "scope_denied"

    # A variant that adds a non-light target requires approval even in Day.
    model = parse_model(
        MODEL.replace(
            "      Hall:\n        default: {on: true, brightness: {var: night_level}}",
            "      Garage:\n        lights: {Door: {on: true}}\n"
            "      Hall:\n        default: {on: true, brightness: {var: night_level}}",
        )
    )
    assert assess_risk(parse(ROUTINE), core.routines.index, [], model=model)["level"] == "owner"
    assert scene_targets("Evening", relay.scenes) == [
        "light-1",
        "light-1",
        "light-1",
        "adaptive",
        "adaptive",
        "sw",
    ]


async def test_scene_tool_called_from_a_routine_keeps_approved_scopes_and_cause(scene_home):
    core, relay, _ = scene_home
    await activate_model(core)
    source = ROUTINE.replace(
        "scene.run: {scene: evening}", "call: {tool: home_scene_run, args: {scene: evening}}"
    )
    version = await core.call("claude", "routines_propose", {"yaml": source})
    assert version["risk"]["level"] == "owner"
    assert set(version["scopes"]) == {"home:control", "routines:run"}
    result = await core.call(
        "owner", "routines_approve", {"routine": "home.lights", "hash": version["hash"]}
    )
    assert result["status"] == "approved", result
    result = await core.call("claude", "routines_run", {"routine": "home.lights"})
    run = result["run_id"]
    await until(lambda: core.routines.store.run(run)["status"] == "succeeded")
    assert relay.writes and all(write[3] == f"routine:{run}" for write in relay.writes)
    assert journal(core, "scene")[0]["actor"] == "routine:home.lights"


async def test_adaptive_follow_manual_off_and_homekit_ownership(scene_home, monkeypatch):
    core, relay, clock = scene_home
    runtime = core.routines.scene_engine
    elevation = [6]
    monkeypatch.setattr(runtime, "elevation", lambda: elevation[0])
    await activate_model(core)
    result = await core.call("claude", "home_scene_run", {"scene": "evening"})
    assert result["status"] == "ok", result.get("error")
    await until(lambda: core.routines.index.chars["adaptive-brightness"]["value"] == 70)
    elevation[0] = 5.8  # Changes stay below both thresholds.
    clock.advance(300)
    baseline = len(relay.writes)
    await runtime.follow(clock())
    assert len(relay.writes) == baseline

    elevation[0] = 0
    clock.advance(300)
    await runtime.follow(clock())
    await until(lambda: relay.characteristic("adaptive-brightness")["value"] == 55)
    assert relay.characteristic("c-bri")["value"] == 55
    assert relay.characteristic("c-temp")["value"] == 350
    assert relay.characteristic("adaptive-temperature")["value"] == 260

    relay.update("c-on", False, origin="write", by="switchboard-control")
    await until(lambda: core.routines.index.chars["c-on"]["value"] is False)
    clock.advance(300)
    baseline = len(relay.writes)
    await runtime.follow(clock())
    assert not any(cid.startswith("c-") for _, cid, _, _ in relay.writes[baseline:])
    relay.update("c-on", True, origin="write", by="switchboard-control")
    await until(lambda: core.routines.index.chars["c-on"]["value"] is True)
    elevation[0] = -6
    clock.advance(300)
    await runtime.follow(clock())
    assert relay.characteristic("c-bri")["value"] == 40
    assert relay.characteristic("c-temp")["value"] == 400
    assert relay.characteristic("adaptive-temperature")["value"] == 260

    relay.update("c-on", False, via="outside")
    relay.update("adaptive-on", False, via="outside")
    await until(lambda: not runtime.active)


async def test_sync_variant_adaptive_projection_reconnect_and_outside_run(scene_home, monkeypatch):
    core, relay, clock = scene_home
    runtime = core.routines.scene_engine
    elevation = [0]
    monkeypatch.setattr(runtime, "elevation", lambda: elevation[0])
    await activate_model(core)
    assert relay.scene_requests == [
        (
            "PUT",
            "apple-1",
            {"home": "Home"},
            {
                "create": False,
                "actions": [
                    {
                        "accessoryId": "light-1",
                        "values": {"on": True, "brightness": 55, "colorTemperature": 350},
                    },
                    {"accessoryId": "adaptive", "values": {"on": True, "brightness": 55}},
                    {"accessoryId": "sw", "values": {"on": False}},
                ],
            },
        )
    ]
    report = await core.call("dot", "home_scenes", {})
    assert report["status"] == "ok", report
    assert report["apple_scenes"][0]["engine_managed"]
    assert report["apple_scenes"][0]["actions"]
    assert actions_by_id(report, "evening")[0]["last_sync"]

    clock.advance(900)
    await runtime.sync(clock())
    assert len(relay.scene_requests) == 1
    elevation[0] = -6
    clock.advance(900)
    await runtime.sync(clock())
    assert relay.scene_requests[-1][3]["actions"][0]["values"]["brightness"] == 40
    await set_var(core, "time_of_day", "Night")
    await until(lambda: len(relay.scene_requests) == 3)
    assert relay.scene_requests[-1][3]["actions"][0]["values"]["brightness"] == 20
    report = await core.call("dot", "home_scenes", {})
    assert actions_by_id(report, "evening")[0]["variant"] == [
        {"by": "time_of_day", "value": "Night", "use": "night"}
    ]
    assert relay.writes == []

    relay.update("c-on", True, origin="scene", scene="Evening")
    relay.update("c-bri", 20, origin="scene", scene="Evening")
    await until(lambda: len(journal(core, "scene")) == 1)
    assert journal(core, "scene")[0]["actor"] == "outside"
    assert runtime.active[("Home", "Hall")].follows
    assert not runtime.manual_until

    relay.scenes[0]["actions"] = []
    relay.disconnect()
    await until(lambda: relay.streams >= 2 and len(relay.scene_requests) == 4)
    await core.backends.home_delete_scene("apple-1")
    assert relay.scene_requests[-1] == ("DELETE", "apple-1")


async def test_sync_creates_scene_and_keeps_its_stable_apple_id(scene_home):
    core, relay, _ = scene_home
    label = "Studio's Evening"
    relay.scenes.clear()
    await activate_model(core, MODEL.replace("label: Evening", f"label: {label}"))
    assert len(relay.scene_requests) == 1
    assert relay.scene_requests[0][:3] == ("PUT", label, {"home": "Home"})
    assert relay.scene_requests[0][3]["create"] is True
    report = await core.call("dot", "home_scenes", {})
    assert report["apple_scenes"][0]["id"] == f"created-{label}"
    assert report["apple_scenes"][0]["engine_managed"] is True


async def test_scene_sync_reports_homerelay_error_code_not_message(scene_home):
    core, relay, _ = scene_home
    relay.scene_errors["Evening"] = (502, "scene_edit_failed")
    relay.scene_errors["apple-1"] = (502, "scene_edit_failed")
    await activate_model(core)
    report = await core.call("dot", "home_scenes", {})
    assert actions_by_id(report, "evening")[0]["sync_problem"] == "home_scene_edit_failed"
    assert "secret" not in json.dumps(report)
    relay.scene_errors["Evening"] = relay.scene_errors["apple-1"] = (500, "weird")
    runtime = core.routines.scene_engine
    runtime.invalidate_sync()
    await runtime.sync(core.routines.clock())
    report = await core.call("dot", "home_scenes", {})
    assert actions_by_id(report, "evening")[0]["sync_problem"] == "backend_error"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("scene_edit_failed", "home_scene_edit_failed"),
        (["scene_edit_failed"], "backend_error"),
        ("scene_edit_failed" + "x" * 8192, "backend_error"),
    ],
)
async def test_scene_create_sync_reports_chunked_errors(scene_home, monkeypatch, code, expected):
    core, relay, _ = scene_home
    relay.scenes.clear()
    relay.scene_errors["Evening"] = (502, code)
    relay.scene_error_first_read = asyncio.Event()
    read = StreamReader.read

    async def signal_first_read(stream, size=-1):
        chunk = await read(stream, size)
        if chunk == b'{"error":':
            relay.scene_error_first_read.set()
        return chunk

    monkeypatch.setattr(StreamReader, "read", signal_first_read)
    await activate_model(core)
    assert relay.scene_requests[0][3]["create"] is True
    report = await core.call("dot", "home_scenes", {})
    scene = actions_by_id(report, "evening")[0]
    assert scene["sync_problem"] == expected and scene["last_sync"] is None
    assert "secret" not in json.dumps(report)


async def test_protected_scene_metadata_and_403_show_a_plan_problem(scene_home):
    core, relay, _ = scene_home
    relay.scenes[0]["kind"] = "sleep"
    plan = await core.call("claude", "home_model_plan", {"yaml": MODEL})
    assert "owner_required" in plan["plan"]["problems"][0]
    await activate_model(core)
    assert relay.scene_requests == []
    relay.scenes[0]["kind"] = "user"
    relay.protected.update({"Evening", "apple-1"})
    runtime = core.routines.scene_engine
    runtime.invalidate_sync()
    await runtime.sync(core.routines.clock())
    report = await core.call("dot", "home_scenes", {})
    assert actions_by_id(report, "evening")[0]["sync_problem"] == "scene_protected"
    assert report["problems"] == ["scenes.evening.sync_to_home: scene_protected"]
    assert relay.writes == []
    with pytest.raises(CapabilityError, match="protects"):
        await core.backends.home_put_scene("Evening", [])


async def test_home_list_complete_filters_and_cursor(scene_home):
    core, relay, _ = scene_home
    relay.rows = [
        light(f"light-{i:03}", f"Light {i:03}", "Hall" if i % 2 else "Office") for i in range(70)
    ]
    report = await core.call("dot", "home_list", {})
    group = report["homes"][0]
    assert len(group["accessories"]) == 70
    assert group["counts"] == {"accessories": 70, "rooms": 1, "scenes": 1}
    assert report["cursor"] is None and not report["truncated"]
    assert set(group["accessories"][0]) == {"id", "name", "room", "category", "reachable"}
    filtered = await core.call(
        "dot", "home_list", {"room": "hALL", "category": "LightBulb", "name": "light 00"}
    )
    assert [row["id"] for row in filtered["homes"][0]["accessories"]] == [
        f"light-{i:03}" for i in (1, 3, 5, 7, 9)
    ]
    relay.rows += [light(f"light-{i:03}", f"Light {i:03}", "Hall") for i in range(70, 240)]
    first = await core.call("dot", "home_list", {"category": "lightbulb"})
    assert first["truncated"] and first["cursor"]
    second = await core.call(
        "dot", "home_list", {"category": "lightbulb", "cursor": first["cursor"]}
    )
    assert not second["truncated"] and second["cursor"] is None
    assert [
        row["id"] for result in (first, second) for row in result["homes"][0]["accessories"]
    ] == [f"light-{i:03}" for i in range(240)]
    invalid = await core.call("dot", "home_list", {"category": "switch", "cursor": first["cursor"]})
    assert invalid["error"]["code"] == "invalid_arguments"


def apple_action(aid, cid, value, kind="on"):
    return {
        "type": "characteristicWrite",
        "targetValue": value,
        "characteristic": {"accessoryId": aid, "id": cid, "type": kind},
    }


@pytest.mark.parametrize(
    "problem",
    [
        "sensitive",
        "opaque",
        "denied",
        "missing_home_denied",
        "unallowlisted_target",
    ],
)
async def test_sync_validates_the_existing_apple_scene_before_edit(scene_home, problem):
    core, relay, _ = scene_home
    source = MODEL
    existing = relay.scenes[0]
    if problem == "sensitive":
        existing["actions"] = [apple_action("garage-1", "c-target", 0, "doorTarget")]
        code = "owner_required"
    elif problem == "opaque":
        existing.pop("actions")
        code = "scene_opaque"
    elif problem == "unallowlisted_target":
        existing["actions"] = [apple_action("other", "other-on", True)]
        change_policy(
            core.config, lambda p: p["allowlists"]["home"].update(deny_accessories=["other"])
        )
        code = "owner_required"
    else:
        if problem == "denied":
            source = MODEL.replace("label: Evening", "label: apple-1")
        else:
            existing.pop("home")
        change_policy(
            core.config, lambda p: p["allowlists"]["home"].update(deny_scenes=["apple-1"])
        )
        code = "resource_denied"
    plan = await core.call("claude", "home_model_plan", {"yaml": source})
    assert actions_by_id(plan["plan"], "evening")[0]["sync_problem"] == code
    await activate_model(core, source)
    assert not relay.scene_requests
    assert not journal(core, "scene_sync_backup")


async def test_sync_creation_requires_explicit_policy_opt_in(scene_home):
    core, relay, clock = scene_home
    relay.scenes.clear()
    change_policy(
        core.config,
        lambda p: p["allowlists"].update(
            home={
                "allow_all_safe": False,
                "accessories": [row["id"] for row in relay.rows],
                "scenes": [],
            }
        ),
    )
    await activate_model(core)
    assert relay.scene_requests == []
    report = await core.call("dot", "home_scenes", {})
    assert actions_by_id(report, "evening")[0]["sync_problem"] == "resource_denied"
    change_policy(core.config, lambda p: p["allowlists"]["home"]["scenes"].append("Evening"))
    runtime = core.routines.scene_engine
    runtime.invalidate_sync()
    await runtime.sync(clock())
    assert relay.scene_requests[0][:3] == ("PUT", "Evening", {"home": "Home"})
    assert relay.scene_requests[0][3]["create"] is True


@pytest.mark.parametrize("ref", ["Evening", "apple-1"])
async def test_scene_backup_restore_and_missing_home_reconciliation(scene_home, ref):
    core, relay, clock = scene_home
    relay.scenes[0].pop("home")
    original = [apple_action("light-1", "c-bri", 32, "brightness")]
    relay.scenes[0]["actions"] = original
    source = MODEL.replace("label: Evening", f"label: {ref}")
    await activate_model(core, source)
    assert relay.scene_requests[0][:3] == ("PUT", "apple-1", {"home": "Home"})
    assert relay.scene_requests[0][3]["create"] is False
    backup = journal(core, "scene_sync_backup")
    assert len(backup) == 1
    assert backup[0]["label"] == "Evening"
    assert backup[0]["scene_id"] == "apple-1"
    assert backup[0]["actions"] == original

    runtime = core.routines.scene_engine
    clock.advance(900)
    await runtime.sync(clock())
    assert len(relay.scene_requests) == 1
    await set_var(core, "time_of_day", "Night")
    await until(lambda: len(relay.scene_requests) == 2)
    assert len(journal(core, "scene_sync_backup")) == 1

    denied = await core.call("dot", "home_scene_sync_restore", {"scene": "evening"})
    assert denied["error"]["code"] == "scope_denied"
    denied = await core.call("agy", "home_scene_sync_restore", {"scene": "evening"})
    assert denied["error"]["code"] == "scope_denied"
    restored = await core.call("claude", "home_scene_sync_restore", {"scene": "evening"})
    assert restored["backup_id"] == backup[0]["id"], restored
    assert restored["sync_suspended"]
    assert relay.scenes[0]["actions"] == original
    assert relay.scene_requests[-1][3] == {
        "create": False,
        "actions": [{"accessoryId": "light-1", "values": {"c-bri": 32}}],
    }
    clock.advance(900)
    runtime.invalidate_sync()
    await runtime.sync(clock())
    assert len(relay.scene_requests) == 3
    report = await core.call("dot", "home_scenes", {})
    assert actions_by_id(report, "evening")[0]["sync_suspended"]
    assert not report["apple_scenes"][0]["engine_managed"]
    await activate_model(core, source.replace("label: Dim", "label: Reading light"))
    assert len(relay.scene_requests) == 4
    assert len(journal(core, "scene_sync_backup")) == 1


@pytest.mark.parametrize(
    "origin", ["external_scene", "routine_scene", "manual", "tool", "tool_events"]
)
async def test_non_engine_activity_ends_adaptive_follow(scene_home, origin, monkeypatch):
    core, relay, clock = scene_home
    runtime = core.routines.scene_engine
    elevation = [6]
    monkeypatch.setattr(runtime, "elevation", lambda: elevation[0])
    await activate_model(core)
    await core.call("claude", "home_scene_run", {"scene": "evening"})
    await until(lambda: core.routines.index.chars["c-bri"]["value"] == 70)
    assert runtime.active[("Home", "Hall")].follows
    if origin in {"tool", "tool_events"}:
        relay.emit_scene_runs = origin == "tool_events"
        result = await core.call("claude", "home_run_scene", {"scene_id": "apple-1"})
        assert result["status"] == "ok", result
        if relay.emit_scene_runs:
            await until(
                lambda: (
                    str(relay.seq)
                    in (core.routines.pending_seq, core.routines.store.meta("homerelay_seq"))
                )
            )
    else:
        info = {
            "external_scene": {"origin": "scene", "scene": "Movie", "by": "living-room-remote"},
            "routine_scene": {"origin": "scene", "scene": "Movie", "cause": "routine:existing"},
            "manual": {"via": "outside"},
        }[origin]
        relay.update("c-bri", 29, **info)
        await until(lambda: core.routines.index.chars["c-bri"]["value"] == 29)
    assert ("Home", "Hall") not in runtime.active
    before = len(relay.writes)
    elevation[0] = -6
    clock.advance(FOLLOW_S)
    await runtime.follow(clock())
    assert len(relay.writes) == before


def with_fade(model=MODEL):
    return model.replace("    adaptive: true", "    adaptive: true\n    fade: 8s", 1)


@pytest.mark.parametrize("preempt", ["run", "undo"])
async def test_new_scene_or_undo_wakes_an_existing_fade(scene_home, preempt):
    core, relay, _ = scene_home
    runtime = core.routines.scene_engine
    await activate_model(
        core, with_fade().replace("    fade: 8s", "    fade: 8s\n    only_if_on: true")
    )
    asleep, resume = asyncio.Event(), asyncio.Event()

    async def sleep(_):
        asleep.set()
        await resume.wait()

    runtime.sleep = sleep
    old = asyncio.create_task(core.call("claude", "home_scene_run", {"scene": "evening"}))
    try:
        await asyncio.wait_for(asleep.wait(), 5)
        tool, scene = (
            ("home_scene_run", "night") if preempt == "run" else ("home_scene_undo", "evening")
        )
        result = await asyncio.wait_for(core.call("claude", tool, {"scene": scene}), 5)
        assert result["status"] == "ok", result
        superseded = await old
        # A newer scene taking over is a yield, not a failure.
        assert superseded["status"] == "ok", superseded
        assert not superseded["interrupted"]
        assert superseded["skipped"]
        assert relay.characteristic("adaptive-brightness")["value"] == (
            20 if preempt == "run" else 50
        )
        assert not any(row["status"] == "partial" for row in journal(core, "scene"))
    finally:
        resume.set()
        await asyncio.gather(old, return_exceptions=True)


@pytest.mark.parametrize("turn_off", [False, True])
async def test_manual_change_during_fade_keeps_the_new_value(scene_home, turn_off):
    core, relay, clock = scene_home
    runtime = core.routines.scene_engine
    await activate_model(
        core, with_fade().replace("    fade: 8s", "    fade: 8s\n    only_if_on: true")
    )
    asleep, resume = asyncio.Event(), asyncio.Event()

    async def sleep(delay):
        asleep.set()
        await resume.wait()
        await clock.sleep(delay)

    runtime.sleep = sleep
    task = asyncio.create_task(core.call("claude", "home_scene_run", {"scene": "evening"}))
    try:
        await asyncio.wait_for(asleep.wait(), 5)
        cid, value = ("adaptive-on", False) if turn_off else ("adaptive-brightness", 24)
        relay.update(cid, value, via="outside")
        await until(lambda: core.routines.index.chars[cid]["value"] == value)
        resume.set()
        result = await task
        # A person's change mid-fade is respected and is not a failure.
        assert result["status"] == "ok", result
        assert not result["interrupted"]
        assert result["skipped"]
        assert relay.characteristic("adaptive-brightness")["value"] == (50 if turn_off else 24)
        assert ("Home", "Hall") not in runtime.active
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_fade_stages_a_low_value_before_switching_an_off_bulb_on(scene_home):
    core, relay, _ = scene_home
    relay.characteristic("c-bri")["value"] = 100
    await core.routines.refresh_index()
    await activate_model(core, with_fade().replace("from: 70, to: 40", "from: 10, to: 10"))
    result = await core.call("claude", "home_scene_run", {"scene": "evening"})
    assert result["status"] == "ok", result
    light_writes = [
        (cid, body["value"]) for _, cid, body, _ in relay.writes if cid.startswith("c-")
    ]
    assert light_writes[:2] == [("c-bri", 1), ("c-on", True)]
    brightness = [value for cid, value in light_writes if cid == "c-bri"]
    assert brightness == sorted(brightness)
    assert brightness[-1] == 10


@pytest.mark.parametrize(("headroom", "expected"), [(6, [51, 52]), (1, [52])])
async def test_fades_skip_quantized_duplicates_and_fit_rate_headroom(
    scene_home, headroom, expected
):
    core, relay, clock = scene_home
    source = (
        with_fade()
        .replace("from: 70, to: 40", "from: 52, to: 52")
        .replace("    fade: 8s", "    fade: 8s\n    only_if_on: true")
    )
    await activate_model(core, source)
    core.routines.writes["adaptive"].extend([clock()] * (WRITES_PER_MINUTE - headroom))
    result = await core.call("claude", "home_scene_run", {"scene": "evening"})
    assert result["status"] == "ok", result
    assert [
        body["value"] for _, cid, body, _ in relay.writes if cid == "adaptive-brightness"
    ] == expected


async def test_off_override_omits_inherited_levels_in_run_and_sync(scene_home):
    core, relay, _ = scene_home
    source = MODEL.replace(
        "          Hall/Switch:", "          Ceiling: {on: false}\n          Hall/Switch:", 1
    )
    await activate_model(core, source)
    report = await core.call("dot", "home_scenes", {})
    assert actions_by_id(report, "evening")[1]["light-1"] == {"on": False}
    assert next(
        row["values"]
        for row in relay.scene_requests[0][3]["actions"]
        if row["accessoryId"] == "light-1"
    ) == {"on": False}
    result = await core.call("claude", "home_scene_run", {"scene": "evening"})
    assert result["status"] == "ok", result
    assert [(cid, body["value"]) for _, cid, body, _ in relay.writes if cid.startswith("c-")] == [
        ("c-on", False)
    ]


async def activate_scene_routine(core, source=ROUTINE):
    version = await core.call("claude", "routines_propose", {"yaml": source})
    assert version["status"] == "proposed", version
    result = await core.call(
        "claude", "routines_activate", {"routine": version["routine"], "hash": version["hash"]}
    )
    assert result["status"] == "approved", result
    return version


def written_accessories(core, relay):
    return {core.routines.index.chars[cid]["accessory_id"] for _, cid, _, _ in relay.writes}


async def run_scoped_routine(core, options):
    await activate_scene_routine(
        core, ROUTINE.replace("scene: evening", f"scene: evening, {options}")
    )
    result = await core.call("claude", "routines_run", {"routine": "home.lights"})
    assert result["status"] == "running", result
    run_id = result["run_id"]
    await until(lambda: core.routines.store.run(run_id)["finished_at"] is not None)
    assert core.routines.store.run(run_id)["status"] == "succeeded"


@pytest.mark.parametrize("tool", ["routines_plan", "routines_propose"])
@pytest.mark.parametrize(
    ("options", "problem"),
    [
        ("rooms: [Attic]", "Attic"),
        ("rooms: []", "non-empty"),
        ("rooms: Hall", "list"),
        ("only_on: 1", "true or false"),
    ],
)
async def test_scene_scope_validation(scene_home, tool, options, problem):
    core, _, _ = scene_home
    await activate_model(core, TWO_ROOMS)
    source = ROUTINE.replace("scene: evening", f"scene: evening, {options}")
    result = await core.call("claude", tool, {"yaml": source})
    assert result["error"]["code"] == "invalid_routine", result
    assert problem in result["error"]["message"], result


async def test_scene_room_scope_writes_and_undo_leave_other_follow_active(scene_home):
    core, relay, _ = scene_home
    runtime = core.routines.scene_engine
    await activate_model(core, TWO_ROOMS)
    assert (await core.call("claude", "home_scene_run", {"scene": "evening"}))["status"] == "ok"
    office = runtime.active[("Home", "Office")]
    relay.writes.clear()

    await run_scoped_routine(core, "rooms: [hall]")
    assert written_accessories(core, relay) == {"light-1", "adaptive", "sw"}
    assert set(journal(core, "scene_snapshot")[0]["values"]) == {"light-1", "adaptive", "sw"}
    assert runtime.active[("Home", "Office")] is office

    relay.writes.clear()
    assert (await core.call("claude", "home_scene_undo", {"scene": "evening"}))["status"] == "ok"
    assert written_accessories(core, relay) == {"light-1", "adaptive", "sw"}
    assert runtime.active[("Home", "Office")] is office


async def test_scene_only_on_scopes_plan_writes_and_follow(scene_home, monkeypatch):
    core, relay, clock = scene_home
    runtime = core.routines.scene_engine
    elevation = [6]
    monkeypatch.setattr(runtime, "elevation", lambda: elevation[0])
    relay.characteristic("sw-on")["value"] = False
    relay.characteristic("other-on")["value"] = True
    await core.routines.refresh_index()
    await activate_model(core, TWO_ROOMS)
    options = "rooms: [Hall], only_on: true"
    source = ROUTINE.replace("scene: evening", f"scene: evening, {options}")
    result = await core.call("claude", "routines_plan", {"yaml": source})
    assert result["status"] == "ok", result
    [step] = result["plan"]["steps"]
    assert [row["accessory_id"] for row in step["actions"]] == ["adaptive"]
    assert any("only if on" in note.lower() for note in step["notes"])
    assert not relay.writes

    await run_scoped_routine(core, options)
    assert written_accessories(core, relay) == {"adaptive"}
    assert set(journal(core, "scene_snapshot")[0]["values"]) == {"adaptive"}

    relay.update("c-on", True, origin="write", cause="routine:fixture")
    await until(lambda: core.routines.index.chars["c-on"]["value"] is True)
    relay.writes.clear()
    elevation[0] = -6
    clock.advance(FOLLOW_S)
    await runtime.follow(clock())
    assert written_accessories(core, relay) == {"adaptive"}


async def test_scene_scoped_toggle_restores_from_a_whole_scene_snapshot(scene_home):
    core, relay, _ = scene_home
    await activate_model(core, TWO_ROOMS)
    first = await core.call("claude", "home_scene_run", {"scene": "evening"})
    assert first["status"] == "ok", first
    await until(lambda: core.routines.index.chars["other-brightness"]["value"] == 60)
    relay.update("other-brightness", 95, origin="write", cause="routine:fixture")
    await until(lambda: core.routines.index.chars["other-brightness"]["value"] == 95)
    office = core.routines.scene_engine.active[("Home", "Office")]
    relay.writes.clear()

    await run_scoped_routine(core, "rooms: [Hall], toggle: true")
    last = journal(core, "scene")[0]
    assert last["mode"] == "toggle_restore"
    assert last["snapshot_id"] == first["snapshot_id"]
    assert written_accessories(core, relay) == {"light-1", "adaptive", "sw"}
    assert relay.characteristic("other-brightness")["value"] == 95
    assert core.routines.scene_engine.active[("Home", "Office")] is office


async def test_scene_scoped_toggle_uses_a_snapshot_for_its_devices(scene_home):
    core, relay, _ = scene_home
    await activate_model(core, TWO_ROOMS)
    await run_scoped_routine(core, "rooms: [Office]")
    office_snapshot = journal(core, "scene_snapshot")[0]["id"]
    await run_scoped_routine(core, "rooms: [Hall]")
    await until(lambda: core.routines.index.chars["other-brightness"]["value"] == 60)
    relay.writes.clear()

    result = await core.call(
        "claude", "home_scene_run", {"scene": "evening", "rooms": ["Office"], "toggle": True}
    )
    assert result["status"] == "ok", result
    assert result["mode"] == "toggle_restore"
    assert result["snapshot_id"] == office_snapshot
    assert written_accessories(core, relay) == {"other"}
    assert relay.characteristic("other-on")["value"] is False


async def test_home_scene_run_only_on_can_turn_a_device_off(scene_home):
    core, relay, _ = scene_home
    await activate_model(core, TWO_ROOMS)
    result = await core.call(
        "claude", "home_scene_run", {"scene": "evening", "rooms": ["Hall"], "only_on": True}
    )
    assert result["status"] == "ok", result
    assert result["applied"] == ["adaptive", "sw"]
    assert result["skipped"] == ["light-1"]
    assert relay.characteristic("sw-on")["value"] is False


@pytest.mark.parametrize("overlap", [False, True])
async def test_scene_scoped_run_leaves_the_other_rooms_fade_running(scene_home, overlap):
    core, relay, clock = scene_home
    runtime = core.routines.scene_engine
    await activate_model(core, with_fade(TWO_ROOMS))
    asleep, resume = asyncio.Event(), asyncio.Event()

    async def sleep(delay):
        asleep.set()
        await resume.wait()
        await clock.sleep(delay)

    runtime.sleep = sleep
    args = {"scene": "evening", **({} if overlap else {"rooms": ["Office"]})}
    old = asyncio.create_task(core.call("claude", "home_scene_run", args))
    try:
        await asyncio.wait_for(asleep.wait(), 2)
        transition = runtime.transition
        version = await activate_scene_routine(
            core, ROUTINE.replace("scene: evening", "scene: evening, rooms: [Hall]")
        )
        result = await core.call("claude", "routines_run", {"routine": version["routine"]})
        await until(lambda: runtime.lock._waiters)
        assert runtime.transition is transition
        assert not transition.stop.is_set()
        assert not transition.ended_rooms
        assert transition.skipped_devices == ({"light-1", "adaptive"} if overlap else set())
        resume.set()
        assert "other" in (await old)["applied"]
        run_id = result["run_id"]
        await until(lambda: core.routines.store.run(run_id)["finished_at"] is not None)
        assert core.routines.store.run(run_id)["status"] == "succeeded"
        assert relay.characteristic("other-brightness")["value"] == 60
        assert runtime.active[("Home", "Office")].follows
    finally:
        resume.set()
        await asyncio.gather(old, return_exceptions=True)


async def test_adaptation_survives_supersession_and_ends_when_routine_disabled(
    scene_home, monkeypatch
):
    core, relay, clock = scene_home
    runtime = core.routines.scene_engine
    elevation = [6]
    monkeypatch.setattr(runtime, "elevation", lambda: elevation[0])
    await activate_model(core)
    original = await activate_scene_routine(core)
    run = (await core.call("claude", "routines_run", {"routine": "home.lights"}))["run_id"]
    await until(lambda: core.routines.store.run(run)["status"] == "succeeded")
    changed = await activate_scene_routine(
        core,
        ROUTINE.replace(
            "triggers: [manual]", "description: A new routine version\ntriggers: [manual]"
        ),
    )
    assert changed["hash"] != original["hash"]
    elevation[0] = 0
    clock.advance(FOLLOW_S)
    await runtime.follow(clock())
    assert relay.characteristic("adaptive-brightness")["value"] == 55
    disabled = await core.call(
        "owner", "routines_disable", {"routine": "home.lights", "reason": "Test adaptive shutdown"}
    )
    assert disabled["status"] in {"ok", "disabled"}, disabled
    elevation[0] = -6
    clock.advance(FOLLOW_S)
    await runtime.follow(clock())
    assert ("Home", "Hall") not in runtime.active
    assert relay.characteristic("adaptive-brightness")["value"] == 55


async def test_off_followup_event_does_not_renew_manual_override(scene_home):
    core, relay, _ = scene_home
    runtime = core.routines.scene_engine
    await activate_model(core)
    await core.call("claude", "home_scene_run", {"scene": "evening"})
    await until(lambda: core.routines.index.chars["c-on"]["value"] is True)
    relay.update("c-bri", 32, via="outside")
    await until(lambda: "light-1" in runtime.manual_until)
    relay.update("c-on", False, via="outside")
    relay.update("c-bri", 0, via="outside")
    await until(lambda: core.routines.index.chars["c-bri"]["value"] == 0)
    assert "light-1" not in runtime.manual_until


@pytest.mark.parametrize("fixture_kind", ["light_service", "switch_only"])
async def test_room_off_handles_unreachable_and_non_bulb_fixtures(scene_home, fixture_kind):
    core, relay, _ = scene_home
    index = core.routines.index
    fixtures = [light("fixture", "Fixture", "Studio")]
    fixtures[0]["category"] = "other"
    if fixture_kind == "light_service":
        unreachable = light("unreachable", "Unreachable", "Studio", on=True)
        unreachable["reachable"] = False
        fixtures.append(unreachable)
    else:
        fixtures = [
            accessory(
                "fixture",
                "Fixture",
                "Studio",
                "switch",
                [service("switch", [char("fixture-on", "on", False, True)])],
            )
        ]
    index.load(relay.rows + fixtures)
    runtime = core.routines.scene_engine
    assert runtime.room_off(("Home", "Studio"))
    index.chars["fixture-on"]["value"] = True
    assert not runtime.room_off(("Home", "Studio"))


async def test_model_activation_refuses_to_escalate_an_active_low_risk_scene_routine(scene_home):
    core, relay, _ = scene_home
    current = await activate_model(core)
    await activate_scene_routine(core)
    relay.rows.append(
        accessory(
            "heater",
            "Heater",
            "Hall",
            "heater",
            [service("heater", [char("heater-on", "on", False, True)])],
        )
    )
    source = MODEL.replace(
        "          Hall/Switch:", "          Heater: {on: true}\n          Hall/Switch:"
    )
    proposed = await core.call("claude", "home_model_propose", {"yaml": source})
    assert proposed["status"] == "proposed", proposed
    result = await core.call(
        "claude",
        "routines_activate",
        {
            "routine": "house.model",
            "hash": proposed["hash"],
        },
    )
    assert result["error"]["code"] == "owner_required", result
    assert "home.lights" in result["error"]["message"]
    assert core.routines.scene_engine.model_version["hash"] == current["hash"]


@pytest.mark.parametrize("toggle", [False, True])
async def test_undo_journals_failure_and_respects_new_homekit_ownership(scene_home, toggle):
    core, relay, _ = scene_home
    await activate_model(core)
    executed = await core.call("claude", "home_scene_run", {"scene": "evening"})
    assert executed["status"] == "ok", executed
    await until(lambda: core.routines.index.chars["c-bri"]["value"] == 70)
    await activate_model(
        core,
        MODEL.replace(
            "          Hall/Switch:",
            "          Ceiling: {adaptive_owner: homekit}\n          Hall/Switch:",
            1,
        ),
    )
    relay.failed_writes.add("c-bri")
    tool = "home_scene_run" if toggle else "home_scene_undo"
    args = {"scene": "evening", **({"toggle": True} if toggle else {})}
    result = await core.call("claude", tool, args)
    assert result["status"] == "partial", result
    assert result["interrupted"] == ["light-1"]
    assert journal(core, "scene")[0]["status"] == "partial"
    assert journal(core, "scene")[0]["mode"] == ("toggle_restore" if toggle else "undo")
    relay.failed_writes.clear()
    # Explicit undo retries the same backup even if the first attempt partially applied it.
    result = await core.call("claude", "home_scene_undo", {"scene": "evening"})
    assert result["status"] == "ok", result
    assert relay.characteristic("c-bri")["value"] == 10
    assert relay.characteristic("c-temp")["value"] == 300


async def test_home_list_can_carry_each_accessory_state(scene_home, monkeypatch):
    core, _, _ = scene_home
    row = {"id": "a1", "name": "Lamp", "room": "Hall", "category": "lightbulb", "reachable": True}
    row["state"] = {"on": True, "brightness": 40, "vendorSecret": "x"}

    async def snapshot(service, path, **kwargs):
        assert path == "/snapshot"
        return [{"id": "h1", "name": "Home", "accessories": [row], "rooms": [], "scenes": []}]

    monkeypatch.setattr(core.backends, "get", snapshot)
    plain = await core.call("dot", "home_list", {"category": "lightbulb"})
    assert "state" not in plain["homes"][0]["accessories"][0]
    full = await core.call("dot", "home_list", {"category": "lightbulb", "states": True})
    assert full["homes"][0]["accessories"][0]["state"] == {"on": True, "brightness": 40}


async def test_home_list_pages_ties_and_keeps_distinct_home_groups(scene_home, monkeypatch):
    core, relay, _ = scene_home
    monkeypatch.setattr("switchboard.domains.home.HOME_PAGE_SIZE", 2)
    relay.inventory_override = [
        {
            "id": "same",
            "name": "First",
            "accessories": [{"id": "a", "name": "Anchor"}],
            "rooms": [{"name": "Same"}],
        },
        {"id": "same", "name": "Second", "rooms": [{"name": "Same"}, {"name": "Same"}]},
    ]
    first = await core.call("dot", "home_list", {})
    assert first["status"] == "ok", first
    assert first["truncated"]
    assert [
        (home["name"], len(home["rooms"]), len(home["accessories"])) for home in first["homes"]
    ] == [("First", 1, 1)]
    second = await core.call("dot", "home_list", {"cursor": first["cursor"]})
    assert second["status"] == "ok", second
    assert not second["truncated"]
    assert [(home["name"], len(home["rooms"])) for home in second["homes"]] == [("Second", 2)]


@pytest.mark.parametrize(
    "invalid",
    [
        {"rooms": None},
        {"id": 12},
        {"accessories": [{"category": 5}]},
        {"accessories": [None]},
        {"scenes": [{"name": 10}]},
    ],
)
async def test_home_list_rejects_malformed_backend_inventory(scene_home, invalid):
    core, relay, _ = scene_home
    relay.inventory_override = [{"id": "home", "name": "Home"} | invalid]
    result = await core.call("dot", "home_list", {"category": "lightbulb"})
    assert result["error"]["code"] == "backend_invalid", result


async def test_scene_coverage_failure_keeps_the_normal_scan_interval(scene_home, monkeypatch):
    core, _, clock = scene_home
    await activate_model(core)
    runtime = core.routines.scene_engine
    attempts = []

    def fail_coverage():
        attempts.append(clock())
        raise RuntimeError("fake coverage failure")

    monkeypatch.setattr(runtime, "observe_coverage", fail_coverage)
    runtime.next_coverage = 0
    await runtime.tick()
    assert runtime.next_coverage == clock() + FOLLOW_S
    clock.advance(5)
    await runtime.tick()
    assert len(attempts) == 1


async def test_scene_sync_retries_listing_errors_promptly(scene_home, monkeypatch):
    core, relay, clock = scene_home
    await activate_model(core)
    runtime = core.routines.scene_engine
    original = core.backends.home_scenes
    attempts = []

    async def fail_once():
        attempts.append(clock())
        if len(attempts) == 1:
            raise CapabilityError("backend_down", "fake temporary scene listing failure")
        return await original()

    monkeypatch.setattr(core.backends, "home_scenes", fail_once)
    relay.scenes[0]["actions"] = []
    runtime.invalidate_sync()
    await runtime.sync(clock())
    assert runtime.next_sync == clock() + SYNC_RETRY_S
    await runtime.sync(clock() + 1)
    assert len(attempts) == 1
    clock.advance(SYNC_RETRY_S)
    await runtime.sync(clock())
    assert len(attempts) == 2
    assert len(relay.scene_requests) == 2
    assert not runtime.sync_problems


async def test_scene_variable_callback_failure_does_not_block_house_events(scene_home, monkeypatch):
    core, _, _ = scene_home
    await activate_model(core)
    runtime = core.routines.scene_engine

    def fail_variables(_changes):
        raise RuntimeError("fake scene variable callback failure")

    monkeypatch.setattr(runtime, "variables_changed", fail_variables)
    await set_var(core, "time_of_day", "Night")
    assert core.routines.house.value("time_of_day") == "Night"
    assert any(
        row["name"] == "time_of_day" and row["value"] == "Night"
        for row in journal(core, "variable")
    )
