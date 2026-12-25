"""HTTP request budgets for the local CLI and MCP bridge."""

DEFAULT_TIMEOUT_S = 60
CI_WAIT_DEFAULT_S = 300


def request_timeout_s(arguments: object, capability: object = None) -> int:
    from .names import canonical_name

    name = canonical_name(capability)
    if isinstance(name, str) and name.startswith("music_"):
        from .domains.music import capability_timeout

        if budget := capability_timeout(name):
            return max(DEFAULT_TIMEOUT_S, budget + 5)

    timeout_s = arguments.get("timeout_s") if isinstance(arguments, dict) else None
    if timeout_s is None and name == "git_ci_wait":
        timeout_s = CI_WAIT_DEFAULT_S
    if type(timeout_s) is int:
        return min(max(DEFAULT_TIMEOUT_S, timeout_s + 30), 3700)
    return DEFAULT_TIMEOUT_S
