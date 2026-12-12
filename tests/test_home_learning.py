"""Home learning with a fake HomeRelay, an injected clock, and synthetic weeks."""

from datetime import date, timedelta

import pytest
import yaml

from switchboard.routines.house import iso
from switchboard.routines.journal import DAY
from switchboard.routines.rhythms import probabilities, summary

from .conftest import change_policy
from .test_house import (
    MODEL,
    ZONE,
    activate,
    activate_model,
    advance,
    at,
    sensor,
    set_variable,
)
from .test_house import (
    house as house,
)
from .test_routines import home as home
from .test_routines import until


async def journal(core, **args):
    response = await core.call("claude", "home_journal", args)
    assert response["status"] == "ok", response
    return response


async def observe(core, fake, cid, value, **attribution):
    eng = core.routines
    seq = fake.push(cid, value, ts=iso(eng.clock()), **attribution)
    await until(lambda: str(seq) in (eng.pending_seq, eng.store.meta("homerelay_seq")))
    return seq


async def suggestions(core, status="new"):
    response = await core.call("claude", "home_suggestions", {"status": status})
    assert response["status"] == "ok", response
    return response["suggestions"]


def context(eng, ts, **values):
    return {**eng.journal.snapshot(ts), **values}


def record(eng, kind, ts, **values):
    with eng.store.db:
        return eng.journal.record(kind, at=ts, **values)


@pytest.mark.parametrize(
    ("attribution", "actor"),
    [
        ({"via": "homerelay", "by": "homeyy"}, "app:homeyy"),
        ({"via": "homerelay", "by": "switchboard-control"}, "unknown"),
        (
            {"via": "automation", "automation": {"id": "scene-1", "name": "Sunset"}},
            "automation:Sunset",
        ),
        ({"via": "outside"}, "outside"),
        ({}, "unknown"),
    ],
)
async def test_observed_actuator_attribution_and_paging(house, attribution, actor):
    core, fake, clock = house
    await observe(core, fake, "main-on", True, **attribution)
    await observe(core, fake, "main-on", False, origin="write", by="homeyy")
    await observe(core, fake, "main-on", True, **attribution)
    await observe(core, fake, "main-on", False, **attribution)
    await observe(core, fake, "motion", True)
    page = await journal(core, kinds=["device"], limit=1)
    assert page["entries"][0]["actor"] == actor
    assert page["entries"][0]["from"] is True
    assert page["entries"][0]["to"] is False
    older = await journal(core, kinds=["device"], limit=1, cursor=page["cursor"])
    assert older["entries"][0]["from"] is False
    assert older["entries"][0]["to"] is True
    assert older["entries"][0]["at"] == iso(clock())
    assert older["cursor"] is None


async def test_routine_actor_and_same_room_overrides(house):
    core, fake, clock = house
    await activate_model(core)
    await activate(
        core,
        """
routine: test.light
triggers: [manual]
steps:
  - home.set: {device: Kitchen/Sink bulb, on: true, brightness: 20}
""",
    )
    run = (await core.call("claude", "routines_run", {"routine": "test.light"}))["run_id"]
    eng = core.routines
    await until(lambda: eng.store.run(run)["finished_at"] is not None)
    await observe(
        core,
        fake,
        "sink-on",
        True,
        via="homerelay",
        by="switchboard-control",
        cause=f"routine:{run}",
    )
    await observe(core, fake, "sink-bri", 20, via="homerelay", cause=f"routine:{run}")
    await observe(core, fake, "c-on", True, via="outside")  # Different room.
    clock.advance(120)
    await observe(core, fake, "sink-bri", 35, via="outside")  # Exactly 15 points.
    await observe(core, fake, "sink-bri", 36, via="outside")
    await observe(core, fake, "main-on", True, via="homerelay", by="homeyy")
    await observe(core, fake, "sink-on", False, via="outside")
    clock.advance(901)
    await observe(core, fake, "sink-bri", 90, via="outside")
    rows = (await journal(core, kinds=["override"], room="Kitchen"))["entries"]
    assert [(r["accessory_id"], r["to"]) for r in rows] == [
        ("k-sink", False),
        ("k-main", True),
        ("k-sink", 36),
    ]
    assert all(r["run"] == run and r["routine"] == "test.light" for r in rows)
    assert "2.0 min after test.light" in rows[1]["what"]
    rows = (await journal(core, kinds=["device"], routine="test.light"))["entries"]
    assert [row["actor"] for row in rows] == ["routine:test.light"] * 2
    finished = (await journal(core, kinds=["routine"], routine="test.light"))["entries"][0]
    assert finished["status"] == "done"
    assert {w["characteristic"] for w in finished["writes"]} == {"on", "brightness"}


async def test_presence_blips_false_off_and_context(house):
    core, fake, clock = house
    eng = core.routines
    await activate_model(core)
    await set_variable(core, "kitchen_off_delay", "30s")
    await set_variable(core, "house_mode", "Sleep")
    await set_variable(core, "guests", True)
    await advance(core, clock, 31)
    await sensor(core, fake, "motion", True)
    await advance(core, clock, 3)
    await sensor(core, fake, "motion", False)
    await advance(core, clock, 30)
    first = (await journal(core, kinds=["presence"]))["entries"][0]
    assert (first["room"], first["room_label"]) == ("kitchen_occupied", "Kitchen")
    assert first["confidence"] == "low"
    assert first["duration_s"] == 33

    await activate(
        core,
        """
routine: test.power_off
triggers: [manual]
steps:
  - home.set: {device: Kitchen/Main light, on: false}
""",
    )
    run = (await core.call("claude", "routines_run", {"routine": "test.power_off"}))["run_id"]
    await until(lambda: eng.store.run(run)["finished_at"] is not None)
    clock.advance(18)
    eng.weather_observation = {
        "status": "ok",
        "stale": False,
        "observed_at": iso(clock()),
        "cloud_cover_percent": 72,
        "temp_f": 51,
    }
    await sensor(core, fake, "motion", True)
    await sensor(core, fake, "presence", 1)
    await advance(core, clock, 3)
    await sensor(core, fake, "motion", False)
    await sensor(core, fake, "presence", 0)
    await advance(core, clock, 30)
    rows = (await journal(core, kinds=["presence", "false_off"]))["entries"]
    assert [r["kind"] for r in rows] == ["presence", "false_off", "presence"]
    assert rows[0]["confidence"] == "high"
    assert rows[1]["gap_s"] == 18
    ctx = rows[1]["context"]
    assert ctx["occupied"] == ["kitchen_occupied"]
    assert ctx["time_of_day"] == "Morning"
    assert ctx["house_mode"] == "Sleep"
    assert ctx["guests"] is True
    assert ctx["cloud"] == 72 and ctx["temp_f"] == 51
    assert ctx["sun_elevation"] == round(ctx["sun_elevation"], 1)
    assert ctx["weekday"] == 0 and ctx["daytype"] == "weekday"
    await core.call("claude", "home_event_fire", {"name": "bedtime"})
    issue = await core.call(
        "claude", "home_issue_add", {"title": "Check the light", "accessory": "k-main"}
    )
    await core.call(
        "claude", "home_issue_update", {"id": issue["issue"]["id"], "status": "resolved"}
    )
    rows = (await journal(core, kinds=["variable", "event", "issue"]))["entries"]
    assert [r["status"] for r in rows if r["kind"] == "issue"] == ["resolved", "open"]
    assert next(r for r in rows if r["kind"] == "event")["by"] == "claude"
    occupancy_entries = [r for r in rows if r.get("name") == "kitchen_occupied"]
    assert all("unknown" in (r["previous"], r["value"]) for r in occupancy_entries)


async def test_compaction_is_batched_and_forget_is_owner_only(house):
    core, _, clock = house
    eng = core.routines
    old = at("2024-11-30", "23:30")
    recent = clock() - 60
    record(
        eng,
        "presence",
        old + 3600,
        room="office",
        room_label="Office",
        confidence="high",
        started=iso(old),
        ended=iso(old + 3600),
        duration_s=3600,
    )
    record(eng, "skip", old, routine="test.light", reason="cooldown")
    record(eng, "device", old, accessory_id="fake-light", actor="outside")
    record(eng, "event", recent, name="bedtime", by="owner")
    assert eng.journal.compact(clock(), batch=1)
    assert eng.journal.compact(clock(), batch=1)
    assert not eng.journal.compact(clock(), batch=2)
    summaries = [
        tuple(row)
        for row in eng.store.db.execute("SELECT * FROM journal_monthly ORDER BY month,kind,subject")
    ]
    assert summaries == [
        ("2024-11", "device", "fake-light", "outside:23", 1),
        ("2024-11", "presence", "office", "weekend:23", 0.5),
        ("2024-11", "routine", "test.light", "skip", 1),
        ("2024-12", "presence", "office", "weekend:00", 0.5),
    ]
    args = {"from": iso(recent), "to": iso(clock())}
    assert (await core.call("dot", "home_journal_forget", args))["error"]["code"] == "scope_denied"
    policy_path = core.config.config_dir / "policy.yaml"
    policy = yaml.safe_load(policy_path.read_text())
    policy["clients"]["claude"]["scopes"].append("routines:approve")
    policy_path.write_text(yaml.safe_dump(policy))
    assert (await core.call("claude", "home_journal_forget", args))["error"][
        "code"
    ] == "owner_required"
    assert (await core.call("owner", "home_journal_forget", args))["deleted"] == 1
    assert (await core.call("owner", "home_journal_forget", args))["deleted"] == 0
    assert (await journal(core))["entries"] == []


def test_rhythm_decay_and_summary_merging():
    old = at("2026-11-02", "09:30")
    recent = at("2026-11-30", "10:00")
    p = probabilities([(old, old + 1800), (recent, recent + 1800)], date(2026, 12, 1), ZONE)
    assert p["weekday"][40] == pytest.approx(2 * p["weekday"][38])
    weekday = [0] * 96
    weekday[38:50] = [0.6] * 12
    assert summary("Office", {"weekday": weekday, "weekend": [0] * 96}) == [
        "Office: usually occupied 09:30–12:30 on weekdays (p≥0.6)"
    ]


def seed_manual(eng, days):
    ids = []
    for day in days:
        ts = at(day, "17:00")
        ids.append(
            record(
                eng,
                "device",
                ts,
                room="kitchen_occupied",
                accessory="Kitchen/Main light",
                accessory_id="k-main",
                characteristic="on",
                to=True,
                actor="outside",
                context=context(eng, ts, time_of_day="Evening", occupied=["kitchen_occupied"]),
            )
        )
    return ids


async def test_manual_habit_plan_dismissal_doubling_and_rate_limit(house):
    core, _, clock = house
    eng = core.routines
    await activate_model(core)
    clock.now = at("2026-12-15", "03:39")
    ids = seed_manual(eng, ["2026-12-01", "2026-12-02", "2026-12-03"])
    assert (await core.call("claude", "home_learn_now", {}))["suggestions"] == 0
    assert (await core.call("claude", "home_learn_now", {}))["error"]["code"] == "rate_limited"
    ids += seed_manual(eng, ["2026-12-04"])
    clock.advance(601)
    assert (await core.call("claude", "home_learn_now", {}))["suggestions"] == 1
    first = (await suggestions(core))[0]
    assert first["kind"] == "manual_habit" and first["evidence"] == ids
    source = first["proposed_change"]["yaml"]
    assert (await core.call("claude", "routines_plan", {"yaml": source}))["status"] == "ok"
    response = await core.call(
        "claude",
        "home_suggestion_update",
        {"id": first["id"], "status": "dismissed", "note": "I prefer using the switch"},
    )
    assert response["suggestion"]["dismissed_signature"]
    ids += seed_manual(eng, ["2026-12-07", "2026-12-08", "2026-12-09"])
    clock.advance(601)
    await core.call("claude", "home_learn_now", {})
    assert await suggestions(core) == []
    ids += seed_manual(eng, ["2026-12-10"])
    clock.advance(601)
    await core.call("claude", "home_learn_now", {})
    second = (await suggestions(core))[0]
    assert second["id"] != first["id"] and second["evidence"] == ids


async def test_override_on_five_of_seven_nights_proposes_boundary(house):
    core, _, clock = house
    eng = core.routines
    model = yaml.safe_load(MODEL)
    model["variables"]["time_of_day"]["schedule"] = [
        {"value": "Morning", "start": {"at": "06:30"}},
        {"value": "Night", "start": {"at": "22:30"}},
    ]
    await activate_model(core, yaml.safe_dump(model))
    clock.now = at("2026-12-15", "03:40")
    evidence = []
    for offset in range(7):
        day = date(2026, 12, 7) + timedelta(days=offset)
        ts = at(day, "22:32")
        ctx = context(eng, ts, time_of_day="Night", period_started=ts - 120)
        record(eng, "routine", ts, routine="home.kitchen_lights", run=f"fake-{offset}", context=ctx)
        if offset < 5:
            evidence.append(
                record(
                    eng,
                    "override",
                    ts + 60,
                    room="kitchen_occupied",
                    routine="home.kitchen_lights",
                    run=f"fake-{offset}",
                    characteristic="on",
                    to=True,
                    accessory_id="k-main",
                    accessory="Kitchen/Main light",
                    context=ctx,
                )
            )
    await eng.learner.tick()
    first = next(row for row in await suggestions(core) if row["kind"] == "override_pattern")
    assert first["evidence"] == evidence
    assert first["confidence"] == pytest.approx(5 / 7)
    assert "5 of 7" in first["why"]
    proposal = first["proposed_change"]
    assert proposal["type"] == "model_yaml"
    assert "22:45 on weekdays" in proposal["summary"]
    assert (await core.call("claude", "home_model_plan", {"yaml": proposal["yaml"]}))[
        "status"
    ] == "ok"
    clock.advance(10)
    await eng.learner.tick()
    assert (await suggestions(core))[0]["updated"] == first["updated"]
    change_policy(
        core.config,
        lambda policy: policy["clients"]["claude"]["scopes"].append("routines:activate"),
    )
    receipt = await core.call(
        "claude", "home_suggestion_update", {"id": first["id"], "status": "accepted"}
    )
    assert receipt["result"]["activation"]["status"] == "approved", receipt
    clock.advance(601)
    await core.call("claude", "home_learn_now", {})
    assert await suggestions(core) == []


async def test_false_off_hold_can_be_accepted_through_the_normal_setting_tool(house):
    core, _, clock = house
    eng = core.routines
    await activate_model(core)
    await set_variable(core, "kitchen_off_delay", "30s")
    for index, gap in enumerate((12, 22, 31), 1):
        record(
            eng,
            "false_off",
            clock() - index * DAY,
            room="kitchen_occupied",
            routine="home.kitchen_lights",
            run=f"fake-{index}",
            gap_s=gap,
            hold_s=30,
        )
    clock.advance(601)
    await core.call("claude", "home_learn_now", {})
    row = (await suggestions(core))[0]
    assert row["proposed_change"] == {
        "type": "setting_change",
        "name": "kitchen_off_delay",
        "from": 30,
        "to": 120,
    }
    result = await core.call(
        "claude", "home_suggestion_update", {"id": row["id"], "status": "accepted"}
    )
    assert result["suggestion"]["status"] == "accepted", result
    assert eng.house.value("kitchen_off_delay") == 120
    clock.advance(601)
    await core.call("claude", "home_learn_now", {})
    assert await suggestions(core) == []
    for index in range(3):
        record(
            eng,
            "false_off",
            clock() + index,
            room="kitchen_occupied",
            routine="home.kitchen_lights",
            run=f"new-{index}",
            gap_s=42,
            hold_s=120,
        )
        clock.advance(601)
        await core.call("claude", "home_learn_now", {})
        assert len(await suggestions(core)) == (1 if index == 2 else 0)


async def test_silent_sensor_opens_and_resolves_an_issue(house):
    core, fake, clock = house
    eng = core.routines
    model = yaml.safe_load(MODEL)
    model["variables"]["office"] = {
        "type": "occupancy",
        "label": "Office",
        "hold": "30s",
        "sensors": ["Hall/Motion"],
    }
    await activate_model(core, yaml.safe_dump(model))
    # Finish any in-flight nightly pass before moving to a new learning day.
    async with eng.learner.feedback:
        clock.now = at("2026-12-21", "03:40")
    for i in range(28):
        day = date(2026, 11, 23) + timedelta(days=i)
        if day.weekday() >= 5:
            continue
        ts = at(day, "09:30")
        room = "office" if i < 17 else "kitchen_occupied"
        record(
            eng,
            "presence",
            ts + 3600,
            room=room,
            room_label=room.capitalize(),
            started=iso(ts),
            ended=iso(ts + 3600),
            confidence="high",
            duration_s=3600,
        )
    await eng.learner.tick()
    rows = (await core.call("claude", "home_issues", {}))["issues"]
    issue = next(row for row in rows if row["kind"] == "silent_sensor")
    assert issue["accessory_id"] == "motion-1"
    result = await core.call("claude", "home_rhythms", {"room": "Office"})
    assert len(result["rooms"][0]["slots"]["weekday"]) == 96
    await sensor(core, fake, "c-motion", True)
    rows = (await core.call("claude", "home_issues", {"status": "resolved"}))["issues"]
    assert any(row["id"] == issue["id"] for row in rows)


@pytest.mark.parametrize(
    "tool,args",
    [
        ("home_journal", {}),
        ("home_journal_forget", {"from": iso(0), "to": iso(1)}),
        ("home_rhythms", {}),
        ("home_insights", {}),
        ("home_suggestions", {}),
        ("home_suggestion_update", {"id": "fake", "status": "dismissed"}),
        ("home_learn_now", {}),
    ],
)
async def test_new_tool_scope_denials(house, tool, args):
    core, _, _ = house
    assert (await core.call("dot", tool, args))["error"]["code"] == "scope_denied"


@pytest.mark.parametrize("grant_activation", [False, True])
async def test_accepting_a_draft_uses_proposal_and_activation_policy(
    house, monkeypatch, grant_activation
):
    core, _, clock = house
    eng = core.routines
    await activate_model(core)
    clock.now = at("2026-12-15", "03:39")
    seed_manual(eng, ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"])
    if grant_activation:
        change_policy(
            core.config, lambda p: p["clients"]["claude"]["scopes"].append("routines:activate")
        )
    asked = []

    async def add(client, args):
        return {"card": "switchboard#1"}

    async def ask(client, args, **kwargs):
        asked.append(args["action"])
        return {"ask": {"id": "ask_" + "0" * 16}}

    monkeypatch.setattr(core.board, "add", add)
    monkeypatch.setattr(core.board, "ask", ask)
    await core.call("claude", "home_learn_now", {})
    suggestion = (await suggestions(core))[0]
    args = {"id": suggestion["id"], "status": "accepted"}
    result = await core.call("claude", "home_suggestion_update", args)
    assert result["suggestion"]["status"] == "accepted", result
    receipt = result["result"]
    target = receipt["proposal"]
    if grant_activation:
        assert receipt["activation"]["status"] == "approved"
        assert eng.store.version(routine=target["routine"], status="active")
        assert not asked
    else:
        assert receipt["approval"]["ask_id"] == "ask_" + "0" * 16
        assert asked == [
            {
                "type": "approve_routine",
                "routine": target["routine"],
                "hash": target["hash"],
            }
        ]
        assert eng.store.version(routine=target["routine"], status="proposed")
    retried = await core.call("claude", "home_suggestion_update", args)
    assert retried["result"] == receipt


def test_rhythm_ignores_missing_hour_and_averages_repeated_hour():
    spring = at("2026-03-08", "01:30")
    p = probabilities([(spring, spring + 3600)], date(2026, 3, 9), ZONE)
    assert p["weekend"][6:14] == [1, 1, 0, 0, 0, 0, 1, 1]
    fall = at("2026-11-01", "01:00", fold=1)
    p = probabilities([(fall, fall + 3600)], date(2026, 11, 2), ZONE)
    assert p["weekend"][4:8] == [0.5] * 4


async def test_journal_replay_and_routine_skip_health(house):
    core, fake, clock = house
    eng = core.routines
    clock.now = at("2026-12-15", "03:39")
    await observe(core, fake, "main-on", True, via="outside")
    await observe(core, fake, "main-on", False, via="outside")
    # Receipt replay after an unclean shutdown must preserve the two transitions.
    event = {
        "type": "characteristic",
        "origin": "notification",
        "characteristicId": "main-on",
        "value": True,
        "via": "outside",
        "ts": iso(clock()),
    }
    await eng.on_frame({"id": "1"}, event)
    assert len((await journal(core, kinds=["device"]))["entries"]) == 2
    for _ in range(5):
        eng.skip("test.light", "conditions not met")
    result = await core.call("claude", "home_learn_now", {})
    assert result["insights"] == 1, result
    insights = (await core.call("claude", "home_insights", {}))["insights"]
    assert insights[0]["kind"] == "routine_health"
    assert len(insights[0]["evidence"]) == 5
