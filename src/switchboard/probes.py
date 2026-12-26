"""Credential-free GET probes of configured local services; no response bodies escape."""

import asyncio
import ipaddress
import math
from copy import deepcopy
from datetime import UTC, datetime
from time import monotonic
from urllib.parse import urlsplit

import aiohttp

from . import _monitor_probe


def is_lan(url):
    return not ipaddress.ip_address(urlsplit(url).hostname).is_loopback


PROBE_TIMEOUT_S = 3
CACHE_TTL_S = 15
RECHECK_AT_ONCE = 5


class HealthProbes:
    def __init__(self, config):
        self.config = config
        self.session = None
        self.task = None
        self.cached = None
        self.cached_at = 0
        self.lan_limit = asyncio.Semaphore(8)
        self.changed = lambda: None  # Core connects this to the change feed.
        self.statuses = None

    async def start(self):
        self.session = aiohttp.ClientSession(
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT_S),
        )

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.session is not None:
            await self.session.close()

    async def health(self):
        if self.cached is not None and monotonic() - self.cached_at < CACHE_TTL_S:
            return deepcopy(self.cached)
        return deepcopy(await self.run())

    async def run(self):
        # Monitoring bypasses the TTL. Concurrent callers may share only an active
        # fresh run, never a cached result; cancellation of a reader doesn't stop it.
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run())
        return await asyncio.shield(self.task)

    async def _run(self):
        services = await asyncio.gather(
            *(self.bounded_probe(probe) for probe in self.config.probes)
        )
        services = await self.recheck(services)
        services.sort(key=lambda row: (row["group"], row["name"]))
        self.cached = {
            "status": "ok",
            "checked_at": datetime.now(UTC).isoformat(),
            "summary": {
                status: sum(row["status"] == status for row in services)
                for status in ("up", "degraded", "down")
            },
            "services": services,
        }
        unknown = sum(row["status"] == "unknown" for row in services)
        if unknown:
            self.cached["summary"]["unknown"] = unknown
        self.cached_at = monotonic()
        # Latency moves on every run; only a changed status is news.
        statuses = [(row["name"], row["status"]) for row in services]
        if statuses != self.statuses:
            self.statuses = statuses
            self.changed()
        return self.cached

    async def recheck(self, services):
        """When half the services or more time out together, ask those again, a few at a time.

        An overloaded Mac did that on 2026-12-25: 28 of 29 read as down while each answered a
        direct request in milliseconds. A real outage fails the second time too."""
        late = [i for i, row in enumerate(services) if row.get("reason") == "timeout"]
        if len(late) < 3 or len(late) * 2 < len(services):
            return services
        limit = asyncio.Semaphore(RECHECK_AT_ONCE)

        async def again(index):
            async with limit:
                return index, await self.bounded_probe(self.config.probes[index])

        services = list(services)
        for index, row in await asyncio.gather(*(again(i) for i in late)):
            services[index] = row
        return services

    async def bounded_probe(self, probe):
        started = monotonic()
        try:
            if self.uses_lan_helper(probe):
                return await self.probe(probe)
            async with asyncio.timeout(max(8, probe.get("timeout_s", PROBE_TIMEOUT_S) + 2)):
                return await self.probe(probe)
        except TimeoutError:
            status, reason = "down", "timeout"
        except Exception:
            status, reason = "degraded", "probe failed"
        return {
            "name": probe["name"],
            "group": probe.get("group", ""),
            "status": status,
            "reason": reason,
            "latency_ms": round((monotonic() - started) * 1000, 2),
        }

    def uses_lan_helper(self, probe):
        return is_lan(probe["url"]) and self.config.backends["eventkit"].get("enabled", False)

    async def probe(self, probe):
        if self.session is None:
            raise RuntimeError("Probe session not started")
        started = monotonic()
        result = {"name": probe["name"], "group": probe.get("group", ""), "status": "down"}
        if self.uses_lan_helper(probe):
            try:
                async with self.lan_limit:
                    # The helper applies its own short request timeout to LAN probes.
                    data = await _monitor_probe.run(
                        "lan", [self.config.backends["eventkit"], probe["url"]], timeout_s=6
                    )
                if not isinstance(data, dict) or data.get("error") == "unavailable":
                    result.update(status="unknown", reason="network probe helper unavailable")
                elif data.get("local_network_denied") is True or data.get("error") in (
                    "denied",
                    "local_network_denied",
                ):
                    result.update(status="unknown", reason="local network permission needed")
                elif "error" in data and data["error"] not in (
                    "timeout",
                    "refused",
                    "unreachable",
                    "tls",
                    "other",
                ):
                    raise ValueError
                elif "error" in data:
                    result["reason"] = data["error"]
                else:
                    code, latency = data.get("http_status"), data.get("latency_ms")
                    if (
                        type(code) is not int
                        or not 100 <= code <= 599
                        or type(latency) not in (int, float)
                        or not math.isfinite(latency)
                        or latency < 0
                    ):
                        raise ValueError
                    result.update(
                        status="up" if code < 500 else "degraded",
                        http_status=code,
                        latency_ms=latency,
                    )
                    return result
            except ValueError:
                result.update(status="unknown", reason="invalid network probe response")
            except TimeoutError:
                result["reason"] = "timeout"
            result["latency_ms"] = round((monotonic() - started) * 1000, 2)
            return result
        try:
            async with self.session.get(
                probe["url"],
                ssl=probe.get("tls_verify", True),
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=probe.get("timeout_s", PROBE_TIMEOUT_S)),
            ) as response:
                result.update(
                    status="up" if response.status < 500 else "degraded",
                    http_status=response.status,
                )
        except (TimeoutError, aiohttp.ServerTimeoutError):
            result["reason"] = "timeout"
        except (aiohttp.ClientError, OSError):
            result["reason"] = "error"
        result["latency_ms"] = round((monotonic() - started) * 1000, 2)
        return result
