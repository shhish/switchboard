"""Public tool identities; legacy dotted callers share the canonical trust binding."""

import difflib
import re

from .errors import CapabilityError


def canonical_name(name):
    if isinstance(name, str) and re.fullmatch(r"[a-z]+\.[a-z][a-z0-9_]*", name):
        return name.replace(".", "_", 1)
    return name


def known_name(name, names, kind, *, code="not_found"):
    """The configured name meant by `name`, ignoring case, spaces and punctuation.

    Otherwise the error lists the closest configured names, so the next call can be right."""
    if name in names:
        return name

    def plain(value):
        return re.sub(r"[^a-z0-9]+", "", value.casefold())

    same = [known for known in names if plain(known) == plain(name)]
    if len(same) == 1 and plain(name):
        return same[0]
    by_plain = {plain(known): known for known in sorted(names)}
    close = [by_plain[key] for key in difflib.get_close_matches(plain(name), by_plain, n=5)]
    close = close or [known for key, known in by_plain.items() if plain(name) in key][:5]
    shown = close or sorted(names)[:30]
    label = "Closest" if close else "Configured"
    raise CapabilityError(code, f"Unknown {kind}. {label}: {', '.join(shown) or 'none'}")
