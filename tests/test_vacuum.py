"""Vacuum capabilities and routine calls against an ephemeral aiohttp bridge."""

from datetime import UTC, datetime

import pytest
from aiohttp import web

from .conftest import change_policy, running_app
from .test_routines import activate, home, until  # noqa: F401

BRIDGE_TOKEN = "fake-bridge-token"
STATUS = {
    "name": "Robot vacuum",
    "model": "Example model",
    "connection": "local",
    "state": "charging",
    "active": False,
    "docked": True,
    "battery": 82,
    "error": None,
    "dock_error": None,
    "fan_speed": None,
    "mop_route": None,
    "water_mode": None,
    "water_shortage": False,
    "mop_attached": None,
    "run_area_m2": None,
    "run_minutes": None,
    "clean_percent": None,
    "dnd": None,
    "updated_at": 1_750_000_000_000,
}
ROOMS = [
    {"segment_id": 17, "name": "Kitchen"},
    {"segment_id": 18, "name": "Café"},
    {"segment_id": 19, "name": None},
]


@pytest.fixture
async def bridge(config):
    responses = {
        "/health": {"state": "ok", "connection": "local", "robot": "charging"},
        "/status": {**STATUS, "serial_number": "internal-field"},
        "/rooms": {"rooms": ROOMS},
    }
    calls = []

    async def handle(request):
        path = request.path
        authorization = request.headers.get("Authorization")
        assert authorization == (None if path == "/health" else f"Bearer {BRIDGE_TOKEN}")
        if request.method == "POST":
            assert path == "/command"
            body = await request.json()
            calls.append(("POST", path, body))
            return web.json_response({"ok": True, "action": body["action"]})
        calls.append(("GET", path, dict(request.query)))
        response = responses[path]
        if isinstance(response, tuple):
            status, body = response
            return web.json_response(body, status=status)
        return web.json_response(response)

    app = web.Application()
    app.router.add_get("/{path}", handle)
    app.router.add_post("/command", handle)
    token_file = config.config_dir / "bridge.token"
    token_file.write_text(BRIDGE_TOKEN)
    token_file.chmod(0o600)
    assert config.backends["roborock"]["enabled"] is False
    async with running_app(app) as url:
        config.backends["roborock"].update(url=url, enabled=True, token_file=str(token_file))
        yield responses, calls


@pytest.fixture
def control(config):
    change_policy(config, lambda policy: policy["clients"]["dot"]["scopes"].append("home:control"))


async def test_status_rooms_and_health(core, bridge):
    _, calls = bridge
    status = await core.call("dot", "vacuum_status", {})
    assert status["outcome"] == "ok"
    assert status["source"] == "roborock"
    assert status["vacuum"] == STATUS
    rooms = await core.call("dot", "vacuum_rooms", {})
    assert rooms["rooms"] == ROOMS
    assert rooms["truncated"] is False
    assert (await core.backends.probe("roborock"))["status"] == "ok"
    assert calls == [("GET", path, {}) for path in ("/status", "/rooms", "/health")]


async def test_unhealthy_bridge_is_reported_down(core, bridge):
    responses, calls = bridge
    responses["/health"] = (503, {"state": "unreachable", "connection": "offline", "robot": None})
    assert (await core.backends.probe("roborock"))["status"] == "down"
    assert calls == [("GET", "/health", {})]


async def test_clean_resolves_room_names_and_reads_fresh_status(core, bridge, control):
    responses, calls = bridge
    responses["/status"].update(state="segment_cleaning", active=True, docked=False)
    result = await core.call(
        "dot", "vacuum_clean", {"action": "start", "rooms": ["  kItChEn  ", "CAFÉ"], "repeat": 2}
    )
    assert result["status"] == "ok"
    assert result["action"] == "clean_rooms"
    assert result["rooms"] == ["Kitchen", "Café"]
    assert result["vacuum"] == {
        **STATUS,
        "state": "segment_cleaning",
        "active": True,
        "docked": False,
    }
    assert calls == [
        ("GET", "/rooms", {}),
        ("POST", "/command", {"action": "clean_rooms", "segments": [17, 18], "repeat": 2}),
        ("GET", "/status", {}),
    ]


@pytest.mark.parametrize("status_reply", [(504, {"error": "timeout"}), {"wrong": "shape"}])
async def test_acknowledged_dock_survives_unavailable_status(core, bridge, control, status_reply):
    responses, calls = bridge
    responses["/status"] = status_reply
    result = await core.call("dot", "vacuum_clean", {"action": "dock"})
    assert result["status"] == "ok"
    assert result["action"] == "dock" and result["rooms"] == []
    assert result["status_unavailable"] is True
    assert "vacuum" not in result
    assert calls == [("POST", "/command", {"action": "dock"}), ("GET", "/status", {})]


async def test_unknown_room_reports_known_names_and_does_not_send_command(core, bridge, control):
    _, calls = bridge
    result = await core.call("dot", "vacuum_clean", {"action": "start", "rooms": ["Porch"]})
    assert result["outcome"] == "not_found"
    assert result["error"]["code"] == "not_found"
    assert "Kitchen, Café" in result["error"]["message"]
    assert calls == [("GET", "/rooms", {})]


async def test_ambiguous_room_does_not_send_command(core, bridge, control):
    responses, calls = bridge
    responses["/rooms"] = {"rooms": [*ROOMS, {"segment_id": 20, "name": "kitchen"}]}
    result = await core.call("dot", "vacuum_clean", {"action": "start", "rooms": ["Kitchen"]})
    assert result["error"]["code"] == "ambiguous"
    assert calls == [("GET", "/rooms", {})]


@pytest.mark.parametrize(
    "args",
    [
        {"action": "pause", "rooms": ["Kitchen"]},
        {"action": "start", "repeat": 2},
        {"action": "start", "rooms": []},
        {"action": "start", "rooms": ["Kitchen"], "repeat": 4},
        {"action": "clean_rooms", "segments": [17]},
    ],
)
async def test_invalid_commands_fail_before_backend_io(core, bridge, control, args):
    _, calls = bridge
    result = await core.call("dot", "vacuum_clean", args)
    assert result["error"]["code"] == "invalid_arguments"
    assert calls == []


async def test_maintenance_combines_supplies_and_faults(core, bridge):
    responses, calls = bridge
    responses["/status"].update(error="Brush jam", dock_error="Bag full", water_shortage=True)
    supplies = [
        {"name": "filter", "used_hours": 135, "life_hours": 150, "left_percent": 10},
        {"name": "sensors", "used_hours": 26.7, "life_hours": 30, "left_percent": 11},
    ]
    responses["/consumables"] = {"consumables": supplies}
    result = await core.call("dot", "vacuum_maintenance", {})
    assert result["consumables"] == supplies
    assert result["faults"] == {
        "error": "Brush jam",
        "dock_error": "Bag full",
        "water_shortage": True,
    }
    assert result["needs_attention"] == [
        "Filter at 10%",
        "Robot error: Brush jam",
        "Dock error: Bag full",
        "Water shortage",
    ]
    assert sorted(calls) == [("GET", "/consumables", {}), ("GET", "/status", {})]


@pytest.mark.parametrize("args, limit", [({}, 10), ({"limit": 1}, 1)])
async def test_history_uses_local_iso_timestamps(core, bridge, args, limit):
    responses, calls = bridge
    run = {
        "begin": 1_750_000_000,
        "end": 1_750_000_900,
        "minutes": 15,
        "area_m2": 24.5,
        "complete": True,
        "start_type": None,
        "clean_type": "segment",
    }
    totals = {"total_hours": 12.5, "total_area_m2": 465.8, "total_runs": 20}
    responses["/history"] = {**totals, "records": [run]}
    result = await core.call("dot", "vacuum_history", args)
    expected = {
        **run,
        "begin": datetime.fromtimestamp(run["begin"], UTC).astimezone().isoformat(),
        "end": datetime.fromtimestamp(run["end"], UTC).astimezone().isoformat(),
    }
    assert result["records"] == [expected]
    assert {key: result[key] for key in totals} == totals
    assert result["limit"] == limit
    assert calls == [("GET", "/history", {"limit": str(limit)})]


async def test_map_projects_geometry_and_omits_image(core, bridge):
    responses, calls = bridge
    responses["/map"] = {
        "map_name": "Main floor",
        "vacuum": {"x": 1250, "y": 3000, "private": "internal-field"},
        "vacuum_room": 17,
        "charger": {"x": 2400, "y": 750},
        "cleaned_rooms": [17],
        "rooms": [{**ROOMS[0], "floor_m2": 9.5, "box_mm": [-500, 2000, 2500, 6000]}],
        "image": {"data": "internal-image"},
        "calibration": ["internal-calibration"],
    }
    result = await core.call("dot", "vacuum_map", {})
    assert result["map_name"] == "Main floor"
    assert result["vacuum"] == {"x": 1.25, "y": 3.0}
    assert result["charger"] == {"x": 2.4, "y": 0.75}
    assert result["vacuum_room_name"] == "Kitchen" and result["vacuum_room"] == 17
    assert result["cleaned_rooms"] == [17]
    assert result["rooms"] == [{**ROOMS[0], "floor_m2": 9.5, "box_m": [-0.5, 2.0, 2.5, 6.0]}]
    assert not {"image", "calibration"} & result.keys()
    assert calls == [("GET", "/map", {})]


@pytest.mark.parametrize(
    "http_status, bridge_code, code",
    [
        (400, "bad_request", "invalid_arguments"),
        (401, "unauthorized", "backend_auth"),
        (502, "device_error", "backend_error"),
        (503, "not_signed_in", "backend_disabled"),
        (409, "nothing_to_resume", "nothing_to_resume"),
        (504, "timeout", "backend_timeout"),
    ],
)
async def test_bridge_errors_are_mapped_with_safe_messages(
    core, bridge, http_status, bridge_code, code
):
    responses, _ = bridge
    responses["/status"] = (http_status, {"error": bridge_code, "message": BRIDGE_TOKEN})
    result = await core.call("dot", "vacuum_status", {})
    assert result["error"]["code"] == code
    assert BRIDGE_TOKEN not in result["error"]["message"]
    if code == "backend_disabled":
        assert "owner" in result["error"]["message"] and "sign-in" in result["error"]["message"]


async def test_policy_denies_control_with_read_scope(core, bridge):
    _, calls = bridge
    result = await core.call("dot", "vacuum_clean", {"action": "start"})
    assert result["error"]["code"] == "scope_denied"
    assert "vacuum_clean" not in {
        cap.name for cap in core.registry.capabilities.values() if core.policy.allowed("dot", cap)
    }
    assert calls == []


async def test_existing_routine_call_path_requires_home_control_and_owner_activation(
    home,  # noqa: F811
    bridge,
):
    core, relay = home
    _, calls = bridge
    source = """
routine: home.vacuum_dock
triggers: [manual]
steps:
  - call: {tool: vacuum_clean, args: {action: dock}}
"""
    change_policy(core.config, lambda p: p["clients"]["claude"]["scopes"].remove("home:control"))
    denied = await core.call("claude", "routines_propose", {"yaml": source})
    assert denied["error"]["code"] == "invalid_routine"
    assert "home:control" in denied["error"]["message"]
    assert calls == []
    change_policy(core.config, lambda p: p["clients"]["claude"]["scopes"].append("home:control"))
    proposed = await activate(core, source)
    assert proposed["risk"]["level"] == "owner"
    run = await core.call("claude", "routines_run", {"routine": proposed["routine"]})
    await until(lambda: core.routines.store.run(run["run_id"])["status"] == "succeeded")
    assert calls == [("POST", "/command", {"action": "dock"}), ("GET", "/status", {})]
    assert relay.writes == []
