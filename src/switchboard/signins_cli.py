"""Local owner credential only; never expose sign-in approval as an agent capability."""

from .core import Core
from .errors import CapabilityError
from .memory_cli import owner
from .oauth import OAuth, OAuthError
from .policy import Policy


async def execute(args, config):
    owner(config, args.client)
    Policy(config.config_dir / "policy.yaml").client(args.client)
    core = Core(config)
    try:
        oauth = core.oauth or OAuth(core)
        if args.action == "list":
            return {"status": "ok", **oauth.listing()}
        if args.action == "revoke":
            return oauth.revoke(args.reference)
        if args.action == "deny":
            return oauth.deny(args.reference)
        if not config.public["enabled"]:
            raise CapabilityError("unavailable", "Public listener is disabled")
        return oauth.approve(args.reference, args.identity)
    except OAuthError:
        raise CapabilityError(
            "invalid_arguments", "Sign-in is missing, expired or unavailable"
        ) from None
    finally:
        await core.close()
