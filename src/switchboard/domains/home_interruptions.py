"""Scoped access to the delivery preferences for home notices."""

from ..routines.notifications import KINDS, LANES
from ..schema import obj, string
from .common import array, output
from .routines import engine

KIND = {"type": "string", "enum": list(KINDS)}
LANE = {"type": "string", "enum": list(LANES)}
PREFERENCE = obj(
    {
        "kind": KIND,
        "label": string(80),
        "lane": LANE,
        "default": LANE,
        "locked": {"type": "boolean"},
    },
    ("kind", "label", "lane", "default", "locked"),
)
PREFERENCES = output(kinds={**array(PREFERENCE), "maxItems": len(KINDS)})


def register(registry):
    @registry.declare(
        "home_interruptions",
        "Home interruption settings",
        "Home notice delivery preferences. Use when checking which notices arrive now, in the "
        "daily digest, or never. Requires home:read. Returns the current and default lanes with "
        "a flag for notices that cannot be turned off.",
        scope="home:read",
        memory=None,
        output_schema=PREFERENCES,
        max_result_chars=4_000,
    )
    async def interruptions(core, client, args):
        return {"status": "ok", "kinds": engine(core).notifications.interruptions()}

    @registry.declare(
        "home_interruptions_set",
        "Set a home interruption preference",
        "Home notice delivery preference. Use when choosing now, digest, or never for a kind. "
        "Requires home:control. Locked notices cannot be turned off. "
        "Returns the updated preferences.",
        obj({"kind": KIND, "lane": LANE}, ("kind", "lane")),
        scope="home:control",
        tier="write",
        idempotent=True,
        memory=None,
        output_schema=PREFERENCES,
        max_result_chars=4_000,
    )
    async def set_interruption(core, client, args):
        notifications = engine(core).notifications
        notifications.set_preference(args["kind"], args["lane"])
        return {"status": "ok", "kinds": notifications.interruptions()}
