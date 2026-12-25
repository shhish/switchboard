"""Change feed: local dashboards wait for a change instead of polling for one.

GET /v1/changes?since=<cursor>&wait_s=<n> answers as soon as a topic moves, with a
version per topic and no data. A client re-reads a tool only when its topic's version
is new. The feed is not a capability, so an idle dashboard writes no audit rows.
"""

import asyncio
import uuid

# Topic -> the read tool whose policy decides who may watch it.
TOPICS = {
    "home_variables": "home_variables",
    "duet": "duet_todos",
    "services": "ops_health",
    "vacuum": "vacuum_status",
    "board": "board_list",
}
# Successful writes by tool prefix. Gitea can also change the board directly, so its
# readers keep a maximum age.
WRITES = {"duet_": "duet", "board_": "board", "vacuum_": "vacuum"}
MAX_WAIT_S = 25


class Changes:
    def __init__(self, core):
        self.core = core
        # Versions restart with the process, so a cursor from before a restart never matches.
        self.epoch = uuid.uuid4().hex[:12]
        self.versions = dict.fromkeys(TOPICS, 0)
        self.moved = asyncio.Event()
        self.closed = False

    def bump(self, topic):
        self.versions[topic] += 1
        self.moved.set()
        self.moved = asyncio.Event()

    def wrote(self, capability):
        """Every successful write through Core."""
        for prefix, topic in WRITES.items():
            if capability.startswith(prefix):
                self.bump(topic)

    def visible(self, client):
        capabilities = self.core.registry.capabilities
        return [
            topic
            for topic, name in TOPICS.items()
            if name in capabilities and self.core.policy.allowed(client, capabilities[name])
        ]

    def state(self, client):
        topics = {topic: self.versions[topic] for topic in self.visible(client)}
        return {
            "cursor": ".".join([self.epoch, *(str(version) for version in topics.values())]),
            "topics": {topic: f"{self.epoch}.{version}" for topic, version in topics.items()},
        }

    async def wait(self, client, since, wait_s):
        self.core.policy.client(client)
        try:
            async with asyncio.timeout(min(max(wait_s, 0), MAX_WAIT_S)):
                while (state := self.state(client))["cursor"] == since and not self.closed:
                    await self.moved.wait()
        except TimeoutError:
            pass
        return {"status": "ok", **state}

    def close(self):
        """Let waiting clients go, so a restart does not wait for them."""
        self.closed = True
        self.moved.set()
