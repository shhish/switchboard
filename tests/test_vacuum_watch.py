from types import SimpleNamespace

from switchboard.vacuum_watch import VacuumWatch


class FakeBackends:
    def __init__(self):
        self.status = {"active": False}
        self.events = {"seq": 0, "gap": False, "events": []}
        self.consumables = {"consumables": []}
        self.writes = []

    async def get(self, name, path="", **kwargs):
        assert name == "roborock"
        if path == "/status":
            return self.status
        if path == "/events":
            return self.events
        if path == "/consumables":
            return self.consumables
        raise AssertionError(path)

    async def request(self, name, path, *, payload=None, method=None, **kwargs):
        self.writes.append((name, path, method, payload))
        return {}


class FakeEngine:
    def __init__(self):
        self.notices = []

    def notify(self, key, title, body, **kwargs):
        self.notices.append((key, title, body, kwargs))
        return "queued"


def make(now=1_000_000.0):
    backends, engine = FakeBackends(), FakeEngine()
    config = SimpleNamespace(backends={"roborock": {"enabled": True}})
    changes = SimpleNamespace(topics=[], bump=lambda topic: changes.topics.append(topic))
    core = SimpleNamespace(backends=backends, routines=engine, config=config, changes=changes)
    return VacuumWatch(core, clock=lambda: now), backends, engine


async def test_mirrors_running_state_only_on_change():
    watch, backends, _ = make()
    await watch.tick()
    await watch.tick()
    assert backends.writes == [("home", "/states/vacuum-running", "PUT", {"on": False})]
    assert watch.core.changes.topics == ["vacuum"]  # The second, unchanged tick is not news.
    backends.status = {"active": True}
    await watch.tick()
    assert backends.writes[-1] == ("home", "/states/vacuum-running", "PUT", {"on": True})


async def test_events_after_start_become_notices_but_history_is_skipped():
    watch, backends, engine = make()
    backends.events = {"seq": 3, "events": [{"seq": 3, "kind": "error", "code": "old"}]}
    await watch.tick()
    assert engine.notices == []  # what happened before we watched is not replayed
    backends.events = {
        "seq": 6,
        "events": [
            {"seq": 4, "kind": "error", "code": "wheels_suspended"},
            {"seq": 5, "kind": "run_finished", "area_m2": 41.5, "minutes": 52},
            {"seq": 6, "kind": "state", "from": "a", "to": "b"},
        ],
    }
    await watch.tick()
    titles = [(n[1], n[3]["tier"]) for n in engine.notices]
    assert titles == [("Vacuum needs help", "normal"), ("Vacuum finished", "digest")]
    assert engine.notices[0][2].startswith("Wheels suspended")
    assert "41.5 m²" in engine.notices[1][2]


async def test_bridge_restart_resets_sequence_without_replaying():
    watch, backends, engine = make()
    backends.events = {"seq": 10, "events": []}
    await watch.tick()
    backends.events = {"seq": 2, "events": [{"seq": 2, "kind": "error", "code": "x"}]}
    await watch.tick()
    assert engine.notices == []
    assert watch.seq == 2


async def test_worn_parts_go_to_digest_once_a_week():
    watch, backends, engine = make()
    backends.consumables = {
        "consumables": [
            {"name": "filter", "left_percent": 4},
            {"name": "main_brush", "left_percent": 60},
        ]
    }
    await watch.tick()
    assert len(engine.notices) == 1
    key, title, body, kwargs = engine.notices[0]
    assert key.startswith("vacuum:wear:filter:") and "4%" in body
    assert kwargs["tier"] == "digest" and kwargs["cooldown"] == 7 * 86400
    await watch.tick()  # within the 6 h check interval: no second read
    assert len(engine.notices) == 1


async def test_disabled_bridge_never_starts():
    watch, _, _ = make()
    watch.core.config.backends["roborock"]["enabled"] = False
    await watch.start()
    assert watch.task is None
