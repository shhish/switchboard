"""Project recorded home activity into read-only playback and timing estimates."""

import json
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime, timedelta
from itertools import accumulate, groupby, pairwise

from .evaluate import word_value
from .journal import DAY, journal_text
from .model import finite, wall_time
from .sun import sun_times

DAY_RESULT_CHARS = 500_000
MAX_MOMENTS = 300
MAX_EXAMPLES = 5
MOMENT_DEVICE_TYPES = {"lock", "lockMechanism", "doorLock", "door", "garageDoor", "fan"}


def day_bounds(day, zone):
    return wall_time(day, "00:00", zone), wall_time(day + timedelta(days=1), "00:00", zone)


def elapsed_minute(at, start):
    return round((at - start) / 60, 4)


def interval(row):
    return tuple(datetime.fromisoformat(row[key]).timestamp() for key in ("started", "ended"))


def light_characteristic(row):
    # Wall switches usually drive lights but HomeKit can't say so. Callers get
    # them with kind "switch" and decide which ones are lamps.
    if row.get("category") in ("lightbulb", "switch"):
        char = row.get("characteristic")
        value = word_value(char, row.get("to"))
        if char == "on" and value in (False, True):
            return char, bool(value)
        if char == "brightness" and finite(value):
            return char, min(100, max(0, value))
    return None


def light_spans(rows, start):
    if not any(char == "on" for _, char, _ in rows):
        return None
    # Binary lights have no brightness characteristic to reconstruct.
    dimmable = any(char == "brightness" for _, char, _ in rows)
    state = {"on": None, "brightness": None if dimmable else 100}

    def level():
        return (state["brightness"] or 0) if state["on"] else 0

    first = bisect_left(rows, (start,))
    state.update((char, value) for _, char, value in rows[:first])
    assumed = state["on"] is None or (state["on"] and state["brightness"] is None)
    spans = [[0, level()]]

    for minute, events in groupby(rows[first:], key=lambda event: int((event[0] - start) / 60)):
        for at, char, value in events:
            state[char] = value
            last_at = at
        if level() != spans[-1][1]:
            # Keep the carry-in at zero and place the opening minute's
            # coalesced change at its observed offset.
            spans.append([minute or (last_at - start) / 60, level()])
    return spans, bool(assumed)


def moment(row, start):
    kind = row["kind"]
    if kind == "routine" and not row.get("writes"):
        return None
    if kind == "device" and (
        row.get("category") not in MOMENT_DEVICE_TYPES
        and row.get("service_type") not in MOMENT_DEVICE_TYPES
    ):
        return None
    data = {"at": elapsed_minute(row["at"], start), "kind": kind}
    for key in ("room", "routine", "scene", "accessory", "characteristic", "from", "to", "gap_s"):
        if key in row:
            value = row[key]
            if isinstance(value, str):
                value = journal_text(value)
            if value is not None or key in ("from", "to"):
                data[key] = value
    return data


def day_playback(rows, day, now, zone, location):
    """Build a local-day timeline from device baselines and journal entries."""
    start, end = day_bounds(day, zone)
    sun = sun_times(day, *location, zone) if location else None
    lights, names, visits, moments = defaultdict(list), {}, [], []
    for row in sorted(rows, key=lambda row: (row["at"], row.get("id", 0))):
        kind = row["kind"]
        if kind == "presence":
            entered, left = interval(row)
            entered, left = max(start, entered), min(end, left)
            if entered < left:
                visits.append(
                    {
                        "room": journal_text(row["room"]),
                        "label": journal_text(row.get("room_label") or row["room"]),
                        "start": elapsed_minute(entered, start),
                        "end": elapsed_minute(left, start),
                    }
                )
        if kind == "device" and row["at"] < end:
            if (change := light_characteristic(row)) and (aid := row.get("accessory_id")):
                lights[aid].append((row["at"], *change))
                bulb = "lightbulb" in (row.get("category"), row.get("service_type"))
                names[aid] = (
                    row.get("accessory") or aid,
                    row.get("room") or "",
                    "light" if bulb else "switch",
                )
        if start <= row["at"] < end and kind in {"routine", "device", "scene", "false_off"}:
            if event := moment(row, start):
                moments.append(event)

    result = {
        "date": day.isoformat(),
        "sunrise": elapsed_minute(sun.sunrise.timestamp(), start) if sun and sun.sunrise else None,
        "sunset": elapsed_minute(sun.sunset.timestamp(), start) if sun and sun.sunset else None,
        "now": elapsed_minute(now, start) if start <= now < end else None,
        "day_minutes": int((end - start) / 60),
        "lights": [],
        "visits": [],
        "moments": moments[-MAX_MOMENTS:],
        "truncated": len(moments) > MAX_MOMENTS,
    }
    # Keep whole light timelines so an omitted transition cannot look like a
    # device remained on. Reserve space for the shared response envelope.
    remaining = DAY_RESULT_CHARS - 1_000 - len(json.dumps(result))
    for aid in sorted(lights):
        if playback := light_spans(lights[aid], start):
            spans, assumed = playback
            name, room, sort = names[aid]
            light = {
                "accessory_id": aid,
                "name": journal_text(name),
                "room": journal_text(room),
                "kind": sort,
                "spans": spans,
            }
            if assumed:
                light["assumed"] = True
            remaining = append_if_fits(result, "lights", light, remaining)
    for visit in sorted(visits, key=lambda v: (v["start"], v["room"])):
        remaining = append_if_fits(result, "visits", visit, remaining)
    return result


def append_if_fits(result, key, item, remaining):
    size = len(json.dumps(item)) + 2
    if size > remaining:
        result["truncated"] = True
        return remaining
    result[key].append(item)
    return remaining - size


def timing_replay(rows, changes, *, current, minimum, maximum, start, now, oldest, zone):
    """Estimate gaps between visits. Raw motion inside a visit is not stored."""
    changes = sorted(changes, key=lambda change: change[0])
    times = [at for at, _ in changes]
    by_room = defaultdict(list)
    assumed, visits, shortest = 0, 0, None
    for row in rows:
        entered, ended = interval(row)
        if ended < start or entered > now:
            continue
        index = bisect_right(times, ended) - 1
        hold = changes[index][1] if index >= 0 else None
        if not finite(hold) or hold <= 0:
            assumed += 1
            hold = current
        # A gap shorter than the delay in force never ended the visit, so it left no trace.
        shortest = hold if shortest is None else min(shortest, hold)
        by_room[row["room"]].append((entered, max(entered, ended - hold)))
        visits += 1
        oldest = entered if oldest is None else min(oldest, entered)

    days = max(0, now - max(start, oldest)) / DAY if oldest is not None else 0
    gaps = []
    for room in by_room.values():
        room.sort()
        for (_, left), (back, _) in pairwise(room):
            if start <= left < back:
                gaps.append((left, back))

    lengths = sorted(back - left for left, back in gaps)
    prefix = list(accumulate(lengths, initial=0))

    def light_seconds(value):
        i = bisect_left(lengths, value)
        return prefix[i] + (len(lengths) - i) * value

    baseline = light_seconds(current)
    options = []
    for step in range(int((maximum - minimum) / 30) + 1):
        value = minimum + step * 30
        options.append(
            {
                "value": value,
                "went_dark": bisect_right(lengths, value + 300) - bisect_right(lengths, value),
                "extra_minutes_per_day": round((light_seconds(value) - baseline) / (60 * days), 4)
                if days
                else 0,
            }
        )

    recent = sorted(
        ((left, back) for left, back in gaps if 300 < back - left <= 1200),
        key=lambda gap: gap[1],
        reverse=True,
    )[:MAX_EXAMPLES]
    return {
        "current": current,
        "min": minimum,
        "max": maximum,
        "days": round(days, 6),
        "visits": visits,
        "assumed_visits": assumed,
        "known_from": shortest,
        "options": options,
        "examples": [
            {
                "left": datetime.fromtimestamp(left, zone).isoformat(),
                "back": datetime.fromtimestamp(back, zone).isoformat(),
                "gap_s": round(back - left, 3),
            }
            for left, back in recent
        ],
    }
