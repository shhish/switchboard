"""All adapters enter here: authorization, validation, grants, timeout and audit."""

import asyncio
import hashlib
import json
import logging
import time
from datetime import UTC, datetime

from .agents import Agents
from .alerts import AlertDelivery
from .approvals import Approvals, SlateApprovalNotifier
from .audit import Audit
from .backends import Backends, OrbApprovalNotifier
from .disk_health import DiskHealth
from .errors import CapabilityError
from .execution import Execution
from .guidance import SkillCatalog
from .jobs import Jobs
from .memory import CALL_CONTEXT, Memory
from .monitor import Monitor
from .names import canonical_name
from .owner_context import OwnerContext
from .policy import Policy
from .probes import HealthProbes
from .schema import drop_undeclared, validate
from .services import Services
from .storage import Storage
from .upstreams.orb import EVENT_METHODS, EVENT_NAMES, READ_TOOLS, TOOLS, WRITE_TOOLS, OrbUpstream
from .upstreams.servers import Servers
from .watches import Watches

log = logging.getLogger(__name__)


class Core:
    def __init__(self, config, registry=None, notifier=None):
        from .board import Board
        from .changes import Changes
        from .domains import build_registry

        self.config = config
        from . import host_pressure

        host_pressure.GOVERNOR_FILE = config.capacity.get("governor_file")
        self.registry = registry or build_registry()
        self.skills = SkillCatalog()
        self.catalog_version = self.catalog_hash()
        self.policy = Policy(config.config_dir / "policy.yaml")
        self.storage = Storage(config.state_dir)
        self.changes = Changes(self)
        self.undeclared = set()
        self.audit = Audit(self.storage, config.log_dir, self.catalog_version)
        from .oauth import OAuth

        self.oauth = OAuth(self) if config.public["enabled"] else None
        self.approvals = Approvals(self.storage, config.approval_ttl_s)
        self.jobs = Jobs(self.storage)
        self.backends = Backends(config)
        self.board = Board(self)
        self.agents = Agents(self.storage.db)
        from .elevate import Elevate, RootActions

        self.elevate = Elevate(config.elevate["socket"])
        self.root_actions = RootActions(self)
        self.probes = HealthProbes(config)
        self.probes.changed = lambda: self.changes.bump("services")
        self.alerts = AlertDelivery(config, self.storage)
        self.watches = Watches(self)
        self.monitor = Monitor(
            config, self.storage, self.probes, self.alerts, self.watches, self.board
        )
        from .brew import Brew
        from .tunnel import Tunnel

        self.brew = Brew(self)
        self.tunnel = Tunnel(self)
        self.services = Services(self)
        self.disk_health = DiskHealth(self)
        self.monitor.disk_health = self.disk_health
        from .storage_breakdown import StorageBreakdown

        self.storage_breakdown = StorageBreakdown(self)
        self.context = OwnerContext(self)
        self.memory = Memory(self)
        from .memory_reflection import record_incident

        self.monitor.on_event(lambda event, name: record_incident(self.memory, event, name))
        self.orb = OrbUpstream(config, self.policy)
        self.servers = Servers(
            config,
            self.registry,
            on_change=self.catalog_changed,
            on_withdrawn=self.tool_withdrawn,
        )
        self.media_request_lock = asyncio.Lock()
        self.watch_state_lock = asyncio.Lock()
        self.notifier = notifier
        from .routines.engine import RoutineEngine
        from .vacuum_watch import VacuumWatch

        self.routines = RoutineEngine(self)
        self.vacuum_watch = VacuumWatch(self)
        if notifier is None and config.backends["orb"].get("enabled", False):
            self.notifier = OrbApprovalNotifier(self.backends)

    def catalog_hash(self):
        """Changes whenever any tool's name, schema or description does, so the stdio
        bridge can tell clients to re-fetch (notifications/tools/list_changed)."""
        tools = [cap.tool() for _, cap in sorted(self.registry.capabilities.items())]
        return hashlib.sha256(json.dumps(tools, sort_keys=True).encode()).hexdigest()[:16]

    def catalog_changed(self):
        self.catalog_version = self.audit.catalog_hash = self.catalog_hash()

    def tool_withdrawn(self, name, tier):
        """An added server changed a shared tool's definition, so agents lost it."""
        self.audit.append(
            client="system",
            capability=name,
            tier=tier,
            decision="denied",
            outcome="withdrawn",
            error_code="upstream_changed",
        )

    async def start(self):
        await self.backends.start()
        await self.root_actions.recover()
        await self.probes.start()
        await self.orb.start()
        await self.servers.start()
        await self.alerts.start()
        await self.monitor.start()
        try:
            await self.vacuum_watch.start()
        except Exception:
            pass  # An optional robot vacuum must never keep Switchboard from serving.
        try:
            await self.routines.start()
        except Exception:
            pass  # Routines wait for HomeRelay; doctor and routines_list report it.
        try:
            from .domains.git import resume_landings

            resume_landings(self)
        except Exception:
            log.warning("Could not resume interrupted PR landings")
        self.maintenance = asyncio.create_task(self.maintain())

    async def maintain(self):
        """Hourly housekeeping that must run even when monitoring is disabled."""
        while True:
            try:
                self.audit.maintain()
            except Exception:
                pass  # Doctor reports audit chain and retention state; serving continues.
            try:
                self.monitor.maintain()
            except Exception:
                pass  # History retention must run even when monitoring is disabled.
            try:
                await self.disk_health.maintain()
            except Exception:
                pass  # Storage discovery must not stop audit housekeeping.
            try:
                self.memory.maintain()
            except Exception:
                pass  # Optional memory housekeeping must not interrupt serving.
            try:
                self.agents.maintain()
            except Exception:
                pass  # Presence retention must not interrupt serving.
            try:
                self.board.prune_ask_media(datetime.now(UTC))
            except Exception:
                pass  # Media retention must not interrupt serving.
            if self.config.backends["gitea"]["enabled"]:
                try:
                    async with asyncio.timeout(30):
                        await self.board.prune_capability_asks()
                except Exception:
                    log.warning("Could not retire stale capability approval asks")
                try:
                    async with asyncio.timeout(30):
                        await self.board.prune_root_asks()
                except Exception:
                    log.warning("Could not retire expired root asks")
                try:
                    async with asyncio.timeout(30):
                        await self.board.prune_signin_asks()
                except Exception:
                    log.warning("Could not retire expired sign-in asks")
            # Last: it can take seconds, and nothing above should wait for it.
            try:
                await asyncio.to_thread(self.audit.compress_oldest)
            except Exception:
                log.warning("Could not compress an old audit log")
            await asyncio.sleep(600)

    async def close(self):
        if task := getattr(self, "maintenance", None):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.root_actions.close()
        await self.vacuum_watch.close()
        await self.routines.close()
        await self.monitor.close()
        await self.alerts.close()
        await self.jobs.close()
        await self.probes.close()
        await self.backends.close()
        await self.servers.close()
        await self.orb.close()
        self.storage.close()

    def tools(self, client):
        self.policy.client(client)
        self.servers.sync()
        return [
            self.registry.capabilities[name].tool()
            for name in sorted(self.registry.capabilities)
            if self.policy.allowed(client, self.registry.capabilities[name])
        ]

    async def mcp_tools(self, client):
        tools = self.tools(client)
        try:
            tools.extend(await self.orb.tools(client))
        except CapabilityError:
            pass  # Doctor reports unavailable mappings; local tools remain usable.
        return sorted(tools, key=lambda tool: tool["name"])

    def events(self, client):
        """Local event declarations, merged with the upstream catalog by the adapter."""
        self.policy.client(client)
        return []

    async def mcp_capabilities(self, client):
        self.policy.client(client)
        capabilities = {
            "tools": {"listChanged": True},
            "prompts": {},
            "resources": {},
            "extensions": {"io.modelcontextprotocol/skills": {}},
        }
        events = await self.orb.events_capability(client)
        if self.events(client) or events is not None:
            capabilities["events"] = events or {}
        return capabilities

    def guidance(self, client, method, params, ctx=None):
        """Public release guidance needs a known client, but no tool scope or grant."""
        decision, outcome = "denied", "error"
        error_code = None
        try:
            self.policy.client(client)
            uri = params.get("uri")
            if method == "resources/read" and isinstance(uri, str) and uri.startswith("memory://"):
                from .guidance import memory_resource

                result = memory_resource(self, client, params)
            else:
                result = self.skills.request(method, params)
                if method == "resources/list" and self.config.memory["enabled"]:
                    from .guidance import memory_resources

                    result["resources"].extend(memory_resources(self, client))
            # An unknown prompt or resource is a denied request, as for unknown tools.
            decision, outcome = "allowed", "ok"
            return result
        except CapabilityError as exc:
            error_code = exc.code
            raise
        finally:
            # Do not persist prompt tasks or arbitrary resource names as plain text.
            self.audit.append(
                client=client,
                capability=method,
                args=params,
                decision=decision,
                outcome=outcome,
                error_code=error_code,
                ctx=ctx,
                hash_fields=frozenset({"task", "name", "uri"}),
            )

    async def federate(self, client, method, params, *, version, meta, ctx=None):
        """Fixed Orb routes share core policy and audit, preserving MCP envelopes."""
        started = time.monotonic()
        error_code = None
        name = params.get("name")
        is_tool = method == "tools/call"
        capability = name if is_tool and isinstance(name, str) and name in TOOLS else method
        tier = (
            "read"
            if (is_tool and isinstance(name, str) and name in READ_TOOLS) or method == "events/list"
            else "write"
        )
        decision, outcome = "denied", "cancelled"
        try:
            self.policy.require_scope(client, "orb:use")
            if is_tool:
                if not isinstance(name, str) or name not in TOOLS:
                    raise CapabilityError("unknown_capability", "Unknown Orb tool")
                if name in WRITE_TOOLS:
                    self.policy.require_allowed("orb", "tools", name)
            elif method not in EVENT_METHODS:
                raise CapabilityError("unknown_capability", "Unknown Orb method")
            elif method != "events/list":
                if not isinstance(name, str) or name not in EVENT_NAMES:
                    raise CapabilityError("unknown_capability", "Unknown Orb event")
                self.policy.require_allowed("orb", "events", name)
            # credentials() enforces mapping before I/O and rechecks file revocation.
            self.orb.credentials(client)
            decision = "allowed"
            envelope = await self.orb.request(client, method, params, version=version, meta=meta)
            outcome = "error" if "error" in envelope or envelope["result"].get("isError") else "ok"
            return envelope
        except CapabilityError as exc:
            outcome = "error"
            error_code = exc.code
            return {"error": {"code": -32000, "message": str(exc), "data": exc.result()}}
        finally:
            # All forwarded payloads are private, including text, URLs and signing secrets.
            self.audit.append(
                client=client,
                capability=capability,
                args="[REDACTED]",
                tier=tier,
                decision=decision,
                outcome=outcome,
                duration=time.monotonic() - started,
                ctx=ctx,
                error_code=error_code,
            )

    async def call(self, client, name, arguments, ctx=None):
        from .domains.common import result_envelope

        ctx = ctx or Execution.new("owner" if client == "owner" else "agent")
        started = time.monotonic()
        name = canonical_name(name)
        self.servers.sync()
        cap = self.registry.capabilities.get(name) if isinstance(name, str) else None
        decision = "denied"
        approval_id = None
        result = None
        try:
            self.policy.client(client)
            if cap is None:
                raise CapabilityError("unknown_capability", "Unknown capability")
            self.policy.require(client, cap)
            cap.check_arguments(arguments)
            args = dict(arguments)
            if cap.preflight:
                # Availability and resource checks precede approval notifications and execution.
                cap.preflight(self, client, args)
            if cap.name in {"approvals_confirm", "approvals_answer"}:
                approval_id = args["approval_id"]
            if cap.tier == "approval" and cap.name != "approvals_confirm":
                approval_id = args.pop("approval_id", None)
                if approval_id is None:
                    detail = cap.approval_detail(self, args) if cap.approval_detail else None
                    result = self.approvals.request(client, name, args, detail=detail)
                    approval_id = result["approval_id"]
                    decision = "approval_required"
                    await self.notify_approval(result, min(5, cap.timeout_s))
                    result = result_envelope(result)
                    return result
                self.approvals.consume(approval_id, client, name, args)
            decision = "allowed"
            async with asyncio.timeout(cap.timeout_s):
                token = CALL_CONTEXT.set(ctx)
                try:
                    result = await cap.handler(self, client, args)
                finally:
                    CALL_CONTEXT.reset(token)
            if not isinstance(result, dict):
                raise CapabilityError("handler_invalid", "Handler did not return a JSON object")
            try:
                json.dumps(result, allow_nan=False)
            except (TypeError, ValueError):
                raise CapabilityError("handler_invalid", "Handler returned invalid JSON") from None
            notes_count = self.memory.attach_notes(client, cap, args, result)
            result = result_envelope(
                result,
                source=self.result_source(cap, result),
                # An added server's own `limit` argument means whatever that server says.
                arguments=None if cap.service.startswith("mcp:") else args,
                verbatim_fields=cap.result_verbatim_fields,
            )
            # Validate the declared output, including future handlers, without leaking values.
            self.report_undeclared(cap.name, drop_undeclared(result, cap.output_schema))
            try:
                validate(result, cap.output_schema, "result")
            except CapabilityError as exc:
                raise CapabilityError(
                    "handler_invalid", f"Handler output violates its schema. {exc}"
                ) from None
            if cap.tier != "read":
                self.changes.wrote(cap.name)
            if notes_count:
                try:
                    from .memory_maintenance import usage

                    with self.storage.db:
                        usage(self.memory, client, "notes", n=notes_count)
                        self.storage.db.executemany(
                            "UPDATE memory SET use_count=use_count+1,last_used_at=? WHERE id=?",
                            [(time.time(), note["id"]) for note in result["notes"]],
                        )
                except Exception:
                    pass  # Statistics must not break a successful entity tool.
            return result
        except CapabilityError as exc:
            result = exc.result()
            return result
        except TimeoutError:
            result = CapabilityError("timeout", "Capability timed out; run sb doctor").result()
            return result
        except Exception:
            result = CapabilityError("internal_error", "Capability failed; run sb doctor").result()
            return result
        finally:
            error = (result or {}).get("error")
            self.audit.append(
                client=client,
                capability=name if isinstance(name, str) else None,
                args=arguments,
                tier=cap.tier if cap else None,
                decision=decision,
                approval_id=approval_id,
                job_id=result.get("job_id") if result else None,
                outcome=(result or {}).get("status", "cancelled"),
                duration=time.monotonic() - started,
                ctx=ctx,
                error_code=error.get("code") if isinstance(error, dict) else None,
                hash_fields=cap.audit_hash_fields if cap else frozenset(),
                result_bytes=len(json.dumps(result, allow_nan=False, default=str))
                if result
                else None,
                result=result,
            )

    def report_undeclared(self, name, paths):
        """Log each undeclared output field once; the caller already has the rest."""
        for path in paths:
            if (name, path) not in self.undeclared:
                self.undeclared.add((name, path))
                log.warning("%s returned an undeclared field: %s", name, path)

    @staticmethod
    def result_source(cap, result):
        if cap.service.startswith("mcp:"):
            return cap.service
        return {
            "home": "homerelay",
            "overseerr": "seerr",
            "NWS": "nws",
            "media": "media-api",
            "media+overseerr": "media-api+seerr",
            "maintenance": "media-doctor",
            "media_compress": "media-doctor",
            "plex": "plex",
            "tautulli": "tautulli",
            "lazylibrarian": "lazylibrarian",
            "things": "things",
            "apple_notes": "apple_notes",
            "music": "music",
            "recipes": "recipes",
            "eventkit": "eventkit",
            "console": "ps5",
            "vacuum": "roborock",
            "gitea": "gitea",
            "local_git": "local_git",
        }.get(cap.service, "switchboard")

    async def notify_approval(self, result, deadline_s):
        async def deliver(notifier):
            try:
                async with asyncio.timeout(deadline_s):
                    return await notifier.notify(dict(result)), False
            except Exception:
                log.warning("Approval notification failed (%s)", type(notifier).__name__)
                return None, True

        orb = self.notifier
        slate = SlateApprovalNotifier(self) if self.config.backends["gitea"]["enabled"] else None
        deliveries = await asyncio.gather(*(deliver(n) for n in (orb, slate) if n is not None))
        for ask_id, failed in deliveries:
            if ask_id:
                result["ask_id"] = ask_id
            if failed:
                result["notification_status"] = "failed; use the Server app, sb approve or sb deny"

    def resolve(self, client, approval_id, approve, ctx=None, *, slate_binding=None):
        started = time.monotonic()
        result = None
        try:
            self.policy.client(client)
            if slate_binding is not None:
                self.policy.require_scope(client, "board:answer")
            elif client != "owner":
                raise CapabilityError("owner_required", "Owner identity required")
            result = self.approvals.resolve(
                approval_id,
                actor=client,
                approve=approve,
                owner_surface_answer=slate_binding is not None,
                expected=slate_binding,
            )
            return result
        except CapabilityError as exc:
            result = exc.result()
            return result
        finally:
            self.audit.append(
                client="owner (Server app)" if slate_binding is not None else client,
                capability="approvals_approve" if approve else "approvals_deny",
                args={"approval_id": approval_id},
                tier="approval",
                decision="allowed" if result and "error" not in result else "denied",
                approval_id=approval_id,
                outcome=(result or {}).get("status", "error"),
                duration=time.monotonic() - started,
                ctx=ctx or Execution.new("owner"),
                error_code=(result or {}).get("error", {}).get("code"),
            )
