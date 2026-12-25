"""One registration module per domain; imports have no I/O side effects."""

from ..registry import Registry
from . import (
    activity,
    agents,
    alerts,
    approvals,
    audit,
    board,
    books,
    calendar,
    console,
    context,
    dns,
    duet,
    elevate,
    feedback,
    git,
    home,
    home_interruptions,
    home_issues,
    home_learning,
    house,
    jobs,
    mac_ops,
    media,
    memory,
    music,
    notes,
    ops,
    recipes,
    reminders,
    routines,
    services,
    storage,
    tasks,
    vacuum,
    watch,
    weather,
)


def build_registry():
    registry = Registry()
    for domain in (ops, media, watch, home, calendar, reminders, tasks, jobs, approvals, feedback):
        domain.register(registry)
    mac_ops.register(registry)
    services.register(registry)
    storage.register(registry)
    books.register(registry)
    context.register(registry)
    weather.register(registry)
    alerts.register(registry)
    recipes.register(registry)
    notes.register(registry)
    music.register(registry)
    console.register(registry)
    vacuum.register(registry)
    dns.register(registry)
    routines.register(registry)
    house.register(registry)
    home_issues.register(registry)
    home_interruptions.register(registry)
    home_learning.register(registry)
    audit.register(registry)
    activity.register(registry)
    git.register(registry)
    git.register_land(registry)
    board.register(registry)
    agents.register(registry)
    elevate.register(registry)
    memory.register(registry)
    duet.register(registry)
    return registry
