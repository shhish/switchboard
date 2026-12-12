"""Propose, check and activate exact versions of routines and the house model."""

from datetime import UTC, datetime

from ..ask_actions import validate_action
from ..errors import CapabilityError
from ..execution import Execution, ulid
from ..memory import CALL_CONTEXT
from ..memory_subjects import MemorySubject
from ..routines.evaluate import HomeIndex, Unresolved
from ..routines.language import MODEL_NAME, RoutineError, definition_hash, parse, routine_steps
from ..routines.risk import activation_summary, activation_targets, assess_risk
from ..routines.store import MODEL_RECORD
from ..routines.validator import check, check_model_references, selectors
from ..schema import obj, string
from .board import ASK_ID, CARD_REF
from .common import array, output

NAME = {"type": "string", "pattern": r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$", "maxLength": 64}
HASH = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
ANY = {"type": "object"}
VERSION_ARGS = {"routine": NAME, "hash": HASH}
ENABLE_ARGS = {"enable_token": string(26), "reason": string(200)}
REQUEST_HINT = obj({**VERSION_ARGS, "ask_id": ASK_ID, "error": string(64)}, VERSION_ARGS)
RISK = obj(
    {"level": {"type": "string", "enum": ["low", "owner"]}, "reasons": array(string())},
    ("level", "reasons"),
)


def iso(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat() if ts else None


def version_row(v, *, full=False, store=None):
    row = {
        "routine": MODEL_NAME if v["routine"] == MODEL_RECORD else v["routine"],
        "version": v["version"],
        "hash": v["hash"],
        "status": v["status"],
        "author": v["author"],
        "scopes": v["scopes"],
        "created_at": iso(v["created_at"]),
        "approved_at": iso(v["approved_at"]),
        "approved_by": v["approved_by"],
    }
    if desc := v["definition"].get("description"):
        row["description"] = desc
    if v.get("note"):
        row["note"] = v["note"]
    if v["status"] == "disabled" and store is not None:
        row["disabled_cause"] = store.disabled_cause(v)
    if full:
        row["yaml"] = v["yaml"]
        if v["routine"] != MODEL_RECORD:
            row["triggers"] = [t["kind"] for t in v["definition"]["triggers"]]
    return row


def run_row(r):
    return {
        "run_id": r["run_id"],
        "routine": r["routine"],
        "hash": r["hash"],
        "status": r["status"],
        "trigger": r["trigger"],
        "started_at": iso(r["started_at"]),
        "finished_at": iso(r["finished_at"]),
        **({"error": r["error"]} if r["error"] else {}),
        **({"reason": r["error"]} if r["status"] == "stopped" and r["error"] else {}),
        **({"cause": r["cause"]} if r["cause"] else {}),
    }


def engine(core):
    if getattr(core, "routines", None) is None:
        raise CapabilityError("routines_unavailable", "The routine engine isn't running")
    return core.routines


async def prepare(core, client, source, *, check_scopes=True, model_hash=None, snapshot=None):
    """Parse and check a definition. Returns (definition, scopes, hash, warnings).
    A dry run (`check_scopes=False`) skips whether the client could author it."""
    try:
        definition = parse(source)
    except RoutineError as exc:
        raise CapabilityError("invalid_routine", "; ".join(exc.problems)) from None
    eng = engine(core)
    needs_home = any(selectors(definition)) or any(
        step["kind"] in ("state.set", "home.scene", "scene.run")
        for _, step in routine_steps(definition)
    )
    if snapshot is None and needs_home and not eng.index_ready:
        await eng.refresh_index()
        if not eng.index_ready:
            raise CapabilityError(
                "home_unavailable", "HomeRelay is unreachable; can't check devices"
            )
    eng.expire_house()
    model = selected_model(eng, model_hash)
    index, scenes = snapshot or (eng.index, eng.scenes)
    scopes, problems, warnings = check(
        core,
        definition,
        index,
        scenes,
        client if check_scopes else None,
        model,
        eng.preview_values(model),
    )
    if problems:
        raise CapabilityError("invalid_routine", "; ".join(problems[:8]))
    return definition, scopes, definition_hash(definition, scopes), warnings, model


def selected_model(eng, hashed):
    active = eng.house.model
    if hashed is None:
        return active
    pending = eng.store.version(routine=MODEL_RECORD, hashed=hashed, status="proposed")
    if not pending:
        raise CapabilityError("not_found", "No pending house model has this hash")
    proposed = pending["definition"]
    return {
        "model": MODEL_NAME,
        "variables": {
            **{k: v for k, v in active["variables"].items() if k not in proposed["events"]},
            **proposed["variables"],
        },
        "scenes": {**active.get("scenes", {}), **proposed.get("scenes", {})},
        "events": {
            **{k: v for k, v in active["events"].items() if k not in proposed["variables"]},
            **proposed["events"],
        },
    }


def matching_version(core, routine, hashed, *, pending=False):
    version = (
        engine(core).store.version(hashed=hashed) if isinstance(hashed, str) and hashed else None
    )
    if (
        version is None
        or (MODEL_NAME if version["routine"] == MODEL_RECORD else version["routine"]) != routine
    ):
        raise CapabilityError("not_found", "No version has this name and hash")
    if pending and version["status"] != "proposed":
        raise CapabilityError("not_found", "This version is no longer pending")
    return version


async def fresh_targets(core, eng, definition):
    steps = {
        step["tool"] if step["kind"] == "call" else step["kind"]
        for _, step in routine_steps(definition)
    }
    needs_states = bool({"state.set", "home_state_set"} & steps)
    needs_scenes = bool({"home.scene", "home_run_scene", "home_run_scene_secure"} & steps)
    if not (
        needs_scenes
        or needs_states
        or {
            "home.set",
            "home.set_secure",
            "scene.run",
            "home_set",
            "home_set_secure",
            "home_scene_run",
            "home_scene_undo",
        }
        & steps
        or any(selectors(definition))
    ):
        return None
    rows = await core.backends.get("home", "/accessories")
    if not isinstance(rows, list):
        raise CapabilityError("backend_invalid", "home: invalid accessory listing")
    index = HomeIndex(eng.clock)
    for _, selector in selectors(definition):
        ref = selector.get("ref", "").casefold()
        needs_states |= ref.startswith(("states/", "state:")) or (
            selector.get("room", "").casefold() == "states"
        )
        try:
            needs_states |= any(
                eng.index.accessories[aid]["room"] == "States"
                for aid in eng.index.accessories_for(selector)
            )
        except Unresolved:
            pass
    if needs_states:
        states = await core.backends.get("home", "/states")
        rows = [*rows, *index.state_rows(states)]
    index.load(rows)
    scenes = await core.backends.home_scenes() if needs_scenes else []
    if not isinstance(scenes, list):
        raise CapabilityError("backend_invalid", "home: invalid scene listing")
    return index, scenes


async def request_approval(core, client, routine, hashed, card=None, *, enable=None):
    eng = engine(core)
    async with eng.approval_asks:
        version = matching_version(core, routine, hashed, pending=not enable)
        action = {"type": "approve_routine", "routine": routine, "hash": hashed, **(enable or {})}
        snapshot = (eng.index, eng.scenes)
        try:
            if version["routine"] == MODEL_RECORD:
                from .house import prepare_model

                *_, index = await prepare_model(core, version["yaml"])
                snapshot = (index, [])
            else:
                snapshot = await fresh_targets(core, eng, version["definition"]) or snapshot
        except CapabilityError:
            # Filing can still work during an outage. Approval compares this snapshot
            # against fresh targets before accepting the tap.
            pass
        if existing := core.board.open_routine_ask(
            validate_action(core, action, routine_snapshot=snapshot), card=card
        ):
            return {"status": "ok", "ask_id": existing["ask_id"]}
        if not card:
            record = await core.board.add(
                client,
                {"title": f"Home {routine}", "column": "Up next"},
            )
            card = record["card"]
        result = await core.board.ask(
            client,
            {
                "kind": "confirm",
                "card": card,
                "prompt": f"Turn on {routine} v{version['version']}?",
                "yes_label": "Turn on",
                "no_label": "Keep off",
                "action": action,
            },
            routine_snapshot=snapshot,
        )
        return {"status": "ok", "ask_id": result["ask"]["id"]}


async def approval_hint(core, client, routine, hashed, *, file_ask=False, enable=None):
    hint = {"routine": routine, "hash": hashed}
    if file_ask:
        try:
            result = await request_approval(core, client, routine, hashed, enable=enable)
            hint["ask_id"] = result["ask_id"]
        except CapabilityError as exc:
            # The proposal remains available to retry with an explicit card.
            hint["error"] = exc.code
    return hint


def check_enable(eng, version, token):
    latest = eng.store.version(routine=version["routine"], status="disabled")
    if (
        version["status"] != "disabled"
        or not latest
        or latest["hash"] != version["hash"]
        or eng.store.version(routine=version["routine"], status="active")
        or eng.store.meta(f"disabled:{version['hash']}") != token
    ):
        raise CapabilityError("changed", "This disabled version changed. Request approval again.")


def record_state(eng, version, who, reason, state):
    eng.journal.record(
        "routine_state",
        routine=version["routine"],
        by=who,
        reason=reason,
        state=state,
        version=version["version"],
        hash=version["hash"],
    )


async def activate_version(
    core,
    approver_label,
    routine,
    hashed,
    *,
    low_client=None,
    tap_summary=None,
    tap_generation=0,
    tap_targets=None,
    enable=None,
):
    eng = engine(core)
    pending = low_client is not None or tap_summary is not None
    async with eng.activation:
        version = matching_version(
            core, routine, hashed, pending=tap_summary is not None and not enable
        )
        receipt = {"routine": routine, "version": version["version"], "hash": hashed}
        if version["status"] == "active":
            return {"status": "already_done", **receipt}
        if enable:
            check_enable(eng, version, enable["enable_token"])
        elif low_client is not None and version["status"] != "proposed":
            raise CapabilityError("not_found", "This version is no longer pending")
        if eng.store.breaker_blocked(version):
            if low_client is not None:
                return {
                    "status": "owner_required",
                    **receipt,
                    "reasons": ["The circuit breaker turned this version off"],
                }
            if tap_summary is None:
                raise CapabilityError("owner_required", "Use the one-tap approval for this version")
        if version["routine"] == MODEL_RECORD:
            from .house import prepare_model

            model, _, checked_hash, _, index = await prepare_model(core, version["yaml"])
            if model.get("vacation_replay"):
                core.policy.require_scope(version["author"], "home:control")
            eng.expire_house()
            values = eng.preview_values(model)
            problems = [
                f"{active['routine']}: {problem}"
                for active in eng.store.active()
                if active["routine"] != MODEL_RECORD
                for problem in check_model_references(active["definition"], model, values)[0]
            ]
            if problems:
                raise CapabilityError("model_in_use", "; ".join(problems))
            for active in eng.versions.values():
                if not (active.get("approved_by") or "").endswith(" (low risk)"):
                    continue
                scene_steps = [
                    step
                    for _, step in routine_steps(active["definition"])
                    if step["kind"] == "scene.run"
                ]
                risk = assess_risk({"steps": scene_steps}, index, (), model=model)
                if risk["level"] == "owner":
                    raise CapabilityError(
                        "owner_required",
                        f"{active['routine']} needs owner review with this house model. "
                        + " ".join(risk["reasons"]),
                    )
            snapshot = (index, [])
        else:
            snapshot = None
            try:
                if pending:
                    snapshot = await fresh_targets(core, eng, version["definition"])
            except CapabilityError:
                if low_client is None:
                    raise
                return {
                    "status": "owner_required",
                    **receipt,
                    "reasons": ["HomeRelay could not verify the routine's write targets"],
                }
            _, _, checked_hash, _, _ = await prepare(
                core, version["author"], version["yaml"], snapshot=snapshot
            )
        if checked_hash != hashed:
            raise CapabilityError(
                "changed", "The routine now needs different scopes. Propose it again."
            )
        if low_client is not None and version["routine"] != MODEL_RECORD:
            risk = assess_risk(
                version["definition"],
                *(snapshot or (eng.index, eng.scenes)),
                model=eng.house.model,
            )
            if risk["level"] == "owner":
                return {"status": "owner_required", **receipt, "reasons": risk["reasons"]}
        summary = activation_summary(
            version, *(snapshot or (eng.index, eng.scenes)), model=eng.house.model
        )
        if (
            tap_summary is not None
            and not enable
            and tap_generation != int(eng.store.meta(f"proposal_generation:{hashed}", 0))
        ):
            raise CapabilityError("changed", "This version was proposed again. Request a new tap.")
        if tap_summary is not None and (
            tap_summary != summary
            or (tap_targets or [])
            != activation_targets(
                version, *(snapshot or (eng.index, eng.scenes)), model=eng.house.model
            )
        ):
            raise CapabilityError(
                "changed", "The routine's targets changed. Request approval again."
            )
        if low_client is not None:
            core.policy.require_scope(low_client, "routines:activate")
        if enable:
            check_enable(eng, eng.store.version(hashed=hashed), enable["enable_token"])
        eng.store.approve(
            hashed,
            approver_label,
            on_approve=(
                lambda: record_state(
                    eng, version, low_client or approver_label, enable["reason"], "enabled"
                )
            )
            if enable
            else None,
        )
        if low_client is not None:
            eng.notify(
                f"routine-activated:{hashed}:{enable['enable_token']}"
                if enable
                else f"routine-activated:{hashed}",
                f"{routine} turned on",
                f"{low_client} turned on {routine}: {summary} Turn off: routines_disable",
                tier="digest",
            )
        # This record identifies the activated version and method, including Server app taps.
        core.audit.append(
            client=low_client or "owner",
            capability="routines_activation",
            tier="write",
            decision="allowed",
            outcome="approved",
            args={**receipt, "approved_by": approver_label},
            ctx=CALL_CONTEXT.get() or Execution.new("owner"),
        )
        await eng.reload()
        return {"status": "approved", **receipt}


def register(registry):
    @registry.declare(
        "routines_list",
        "List routines",
        "Home routines (automations): which exist, which are active, last runs. "
        "Use when checking which home routines exist, which are active and how they last ran. "
        "Requires routine read access. Returns each routine's newest version, status, last run "
        "and the engine's health.",
        obj(),
        scope="routines:read",
        output_schema=output(routines=array(), engine=ANY),
        memory=MemorySubject("routines", result_paths=("routines[].routine",)),
    )
    async def list_routines(core, client, args):
        eng = engine(core)
        latest = {}
        for v in eng.store.versions():
            if v["routine"] == MODEL_RECORD:
                continue
            latest.setdefault(v["routine"], v)
            if v["status"] == "active":
                latest[v["routine"]] = v
        rows = []
        for name, v in sorted(latest.items()):
            row = version_row(v, store=eng.store)
            if runs := eng.store.runs(name, 1):
                row["last_run"] = {"status": runs[0]["status"], "at": iso(runs[0]["started_at"])}
            if skip := eng.skips.get(name):
                row["last_skip"] = {"reason": skip["reason"], "at": iso(skip["at"])}
            rows.append(row)
        return {"status": "ok", "routines": rows, "engine": eng.status()}

    @registry.declare(
        "routines_get",
        "Show a routine",
        "Home routine detail: YAML, versions, approved scopes and recent runs. "
        "Use when reading a routine's YAML, versions, approved scopes and recent runs. "
        "Requires the routine name. Returns every version, newest first.",
        obj({"routine": NAME}, ("routine",)),
        scope="routines:read",
        output_schema=output(routine=string(64), versions=array(), runs=array()),
        memory=MemorySubject(
            "routines", arg_keys=("routine",), result_paths=("routine", "runs[].routine")
        ),
    )
    async def get_routine(core, client, args):
        eng = engine(core)
        versions = eng.store.versions(args["routine"])
        if not versions:
            raise CapabilityError("not_found", "No routine by that name")
        return {
            "status": "ok",
            "routine": args["routine"],
            "versions": [version_row(v, full=True, store=eng.store) for v in versions[:10]],
            "runs": [run_row(r) for r in eng.store.runs(args["routine"], 10)],
        }

    @registry.declare(
        "routines_runs",
        "Routine runs",
        "Home routine run history: what a routine did and why. "
        "Use when checking what a routine did and why. Requires a routine name, a run ID, or "
        "neither for all routines. Returns recent runs, or one run's journaled steps.",
        obj(
            {
                "routine": NAME,
                "run_id": string(40),
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            }
        ),
        scope="routines:read",
        output_schema=output(runs=array(), steps=array()),
        memory=MemorySubject(
            "routines", arg_keys=("routine",), result_paths=("routine", "runs[].routine")
        ),
    )
    async def runs(core, client, args):
        eng = engine(core)
        if run_id := args.get("run_id"):
            run = eng.store.run(run_id)
            if run is None:
                raise CapabilityError("not_found", "No run with that ID")
            steps = [
                {
                    k: s[k]
                    for k in ("path", "kind", "status", "output", "error")
                    if s.get(k) is not None
                }
                | {"at": iso(s["started_at"])}
                | ({"wake_at": iso(s["wake_at"])} if s["wake_at"] is not None else {})
                | (
                    {"targets": s["detail"]["targets"]}
                    if s["kind"] == "home.set" and (s["detail"] or {}).get("targets")
                    else {}
                )
                for s in eng.store.steps(run_id)
            ]
            return {
                "status": "ok",
                "runs": [run_row(run)],
                "steps": steps,
                "limit": args.get("limit", 20),
            }
        limit = args.get("limit", 20)
        rows = eng.store.runs(args.get("routine"), limit)
        return {"status": "ok", "runs": [run_row(r) for r in rows], "steps": [], "limit": limit}

    @registry.declare(
        "routines_propose",
        "Propose a routine",
        "Home routine proposal. Use when drafting an Apple Home automation. Requires routine "
        "YAML. Returns the pending version, risk, scopes, dry run and approval hint. "
        "Routines that need the owner get a Slate ask.",
        obj({"yaml": string(20_000), "model_hash": HASH}, ("yaml",)),
        scope="routines:propose",
        tier="write",
        idempotent=True,
        timeout_s=30,
        audit_hash_fields=frozenset({"yaml"}),
        output_schema=output(
            routine=string(64),
            version={"type": "integer"},
            hash=HASH,
            scopes=array({"type": "string"}),
            warnings=array({"type": "string"}),
            plan=ANY,
            risk=RISK,
            request_approval=REQUEST_HINT,
            approve=string(200),
            existing={"type": "boolean"},
        ),
        memory=MemorySubject(
            "routines", arg_keys=("routine",), result_paths=("routine", "runs[].routine")
        ),
    )
    async def propose(core, client, args):
        definition, scopes, hashed, warnings, model = await prepare(
            core, client, args["yaml"], model_hash=args.get("model_hash")
        )
        eng = engine(core)
        stored = eng.store.add_version(
            definition["routine"], args["yaml"], definition, scopes, client, hashed
        )
        plan = await eng.plan(definition, model)
        command = f"sb routines approve {definition['routine']} {hashed}"
        risk = assess_risk(definition, eng.index, eng.scenes, model=model)
        hint = await approval_hint(
            core,
            client,
            definition["routine"],
            hashed,
            file_ask=stored["status"] == "proposed" and risk["level"] == "owner",
        )
        return {
            "status": "proposed" if not stored["existing"] else stored["status"],
            "routine": definition["routine"],
            "version": stored["version"],
            "hash": hashed,
            "scopes": sorted(scopes),
            "warnings": warnings,
            "plan": plan,
            "risk": risk,
            "request_approval": hint,
            "approve": command,
            "existing": stored["existing"],
        }

    @registry.declare(
        "routines_plan",
        "Dry-run a routine",
        "Dry-run a home routine: what it would do right now. "
        "Use when checking what a routine would do right now without doing it. Requires YAML, "
        "or a routine name for its active version. Returns resolved devices, next scheduled "
        "times, current values and steps. Supply a pending model hash to include its variables "
        "and events.",
        obj({"routine": NAME, "yaml": string(20_000), "model_hash": HASH}),
        scope="routines:read",
        timeout_s=30,
        output_schema=output(plan=ANY, routine=string(64)),
        memory=MemorySubject(
            "routines", arg_keys=("routine",), result_paths=("routine", "runs[].routine")
        ),
    )
    async def plan(core, client, args):
        eng = engine(core)
        if "yaml" in args:
            definition, _, _, _, model = await prepare(
                core, client, args["yaml"], check_scopes=False, model_hash=args.get("model_hash")
            )
        elif "routine" in args:
            version = eng.store.version(
                routine=args["routine"], status="active"
            ) or eng.store.version(routine=args["routine"])
            if version is None:
                raise CapabilityError("not_found", "No routine by that name")
            definition = version["definition"]
            eng.expire_house()
            model = selected_model(eng, args.get("model_hash"))
            problems, _ = check_model_references(definition, model, eng.preview_values(model))
            if problems:
                raise CapabilityError("invalid_routine", "; ".join(problems[:8]))
        else:
            raise CapabilityError("invalid_arguments", "Give yaml or routine")
        return {
            "status": "ok",
            "routine": definition["routine"],
            "plan": await eng.plan(definition, model),
        }

    @registry.declare(
        "routines_run",
        "Run a routine now",
        "Run an approved home routine now. "
        "Use when the owner asks to run an approved routine that has a manual trigger. "
        "Requires the routine name. Conditions are skipped for manual runs. Returns the run ID.",
        obj({"routine": NAME}, ("routine",)),
        scope="routines:run",
        tier="write",
        idempotent=False,
        output_schema=output(run_id={"type": ["string", "null"]}),
        memory=MemorySubject(
            "routines", arg_keys=("routine",), result_paths=("routine", "runs[].routine")
        ),
    )
    async def run_now(core, client, args):
        run_id = await engine(core).run_manual(args["routine"], client)
        if run_id is None:
            raise CapabilityError("blocked", "The run didn't start (see routines_list last_skip)")
        return {
            "status": "running" if run_id != "queued" else "queued",
            "run_id": None if run_id == "queued" else run_id,
        }

    @registry.declare(
        "routines_disable",
        "Turn a routine off",
        "Turn a home routine off. "
        "Use when a routine misbehaves or the owner asks to stop it. Requires the routine and a "
        "short reason. Returns the disabled routine after stopping its runs.",
        obj({"routine": NAME, "reason": string(200)}, ("routine", "reason")),
        scope="routines:disable",
        tier="write",
        idempotent=True,
        output_schema=output(routine=string(64)),
        memory=MemorySubject(
            "routines", arg_keys=("routine",), result_paths=("routine", "runs[].routine")
        ),
    )
    async def disable(core, client, args):
        eng = engine(core)
        async with eng.activation:
            version = eng.store.version(routine=args["routine"], status="active")
            if not version:
                raise CapabilityError("not_found", "No active routine by that name")

            eng.store.disable_version(
                version,
                "person",
                ulid(eng.clock()),
                f"{client}: {args['reason']}",
                on_change=lambda: record_state(eng, version, client, args["reason"], "disabled"),
            )
            await eng.reload()
        return {"status": "disabled", "routine": args["routine"]}

    @registry.declare(
        "routines_enable",
        "Turn a disabled routine back on",
        "Re-enable a home routine. Use when turning a disabled workflow back on. Requires its "
        "name, disabled version hash and activation access. Returns its version or a Slate ask.",
        obj(VERSION_ARGS, VERSION_ARGS),
        scope="routines:activate",
        tier="write",
        idempotent=True,
        timeout_s=30,
        memory=MemorySubject("routines", arg_keys=("routine",), result_paths=("routine",)),
        output_schema=output(
            routine=NAME,
            version={"type": "integer"},
            hash=HASH,
            reasons=array(string()),
            ask_id=ASK_ID,
            request_approval=REQUEST_HINT,
        ),
    )
    async def enable_routine(core, client, args):
        eng = engine(core)
        routine, hashed = args["routine"], args["hash"]
        version = matching_version(core, routine, hashed)
        if not eng.store.version(routine=routine, hashed=hashed, status="active"):
            latest = eng.store.version(routine=routine, status="disabled")
            if (
                not latest
                or latest["hash"] != hashed
                or eng.store.version(routine=routine, status="active")
            ):
                raise CapabilityError("changed", "Use the exact disabled version hash")
        token_key = f"disabled:{hashed}"
        token = eng.store.meta(token_key)
        if not token and version["status"] == "disabled":
            token = ulid(eng.clock())
            eng.store.set_meta(token_key, token)
        enable = {"enable_token": token, "reason": "Turned back on"}
        result = await activate_version(
            core, f"{client} (low risk)", routine, hashed, low_client=client, enable=enable
        )
        if result["status"] == "owner_required":
            hint = await approval_hint(core, client, routine, hashed, file_ask=True, enable=enable)
            result["request_approval"] = hint
            if "ask_id" in hint:
                result["ask_id"] = hint["ask_id"]
        result.setdefault("reasons", [])
        return result

    @registry.declare(
        "routines_approve",
        "Approve a routine or house model",
        "Approve a home routine or house model version (owner only). "
        "Use when the owner has reviewed a proposed version and wants it live. Requires the owner "
        "and the exact version hash. Returns the activated version, which replaces the old one.",
        obj({"routine": NAME, "hash": HASH}, ("routine", "hash")),
        scope="routines:approve",
        tier="write",
        idempotent=True,
        timeout_s=30,
        output_schema=output(routine=string(64), version={"type": "integer"}, hash=HASH),
        memory=MemorySubject(
            "routines", arg_keys=("routine",), result_paths=("routine", "runs[].routine")
        ),
    )
    async def approve(core, client, args):
        if client != "owner":
            raise CapabilityError("owner_required", "Only the owner approves routines")
        return await activate_version(core, client, args["routine"], args["hash"])

    @registry.declare(
        "routines_request_approval",
        "Request routine approval",
        "Server app approval for a pending home routine or house model. Use when the owner "
        "should review a version. Requires its name and exact hash. Optionally supply an "
        "open Slate card. Returns the one-tap confirmation ask ID.",
        obj({**VERSION_ARGS, "card": CARD_REF}, VERSION_ARGS),
        scope="routines:propose",
        tier="write",
        idempotent=True,
        timeout_s=30,
        output_schema=output(ask_id=ASK_ID),
        memory=MemorySubject("routines", arg_keys=("routine",)),
    )
    async def ask_approval(core, client, args):
        return await request_approval(core, client, args["routine"], args["hash"], args.get("card"))

    @registry.declare(
        "routines_activate",
        "Activate a low-risk routine",
        "Low-risk home routine and house model activation. Use when turning on a pending "
        "version. Requires the name, exact hash and owner-granted routines:activate scope. "
        "Returns the activated version or owner_required with risk reasons and a Slate ask.",
        obj(VERSION_ARGS, VERSION_ARGS),
        scope="routines:activate",
        tier="write",
        idempotent=True,
        timeout_s=30,
        output_schema=output(
            routine=NAME,
            version={"type": "integer"},
            hash=HASH,
            reasons=array(string()),
            ask_id=ASK_ID,
            request_approval=REQUEST_HINT,
        ),
        memory=MemorySubject("routines", arg_keys=("routine",), result_paths=("routine",)),
    )
    async def self_activate(core, client, args):
        routine, hashed = args["routine"], args["hash"]
        result = await activate_version(
            core, f"{client} (low risk)", routine, hashed, low_client=client
        )
        if result["status"] == "owner_required":
            hint = await approval_hint(core, client, routine, hashed, file_ask=True)
            result.update(
                request_approval=hint,
                **({"ask_id": hint["ask_id"]} if "ask_id" in hint else {}),
            )
        else:
            result["reasons"] = []
        return result

    @registry.declare(
        "routines_pause",
        "Pause or resume all routines",
        "Pause or resume all home routines (owner only). "
        "Use when the owner wants every routine stopped at once, or resumed. Requires the owner. "
        "Returns the new state; running routines stop at their next step.",
        obj({"paused": {"type": "boolean"}}, ("paused",)),
        scope="routines:approve",
        tier="write",
        idempotent=True,
        output_schema=output(paused={"type": "boolean"}),
        memory=MemorySubject("routines", subjects=("routines",)),
    )
    async def pause(core, client, args):
        if client != "owner":
            raise CapabilityError("owner_required", "Only the owner pauses routines")
        eng = engine(core)
        eng.store.set_meta("paused", "1" if args["paused"] else "0")
        if args["paused"]:
            eng.replay.state_changed()
            for _routine, run_ids in list(eng.running.items()):
                for run_id in list(run_ids):
                    eng.cancel(run_id, "paused")
        return {"status": "paused" if args["paused"] else "resumed", "paused": args["paused"]}
