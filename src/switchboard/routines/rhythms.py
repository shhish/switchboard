"""Occupancy and routine times in local wall-clock slots."""

import json
from collections import defaultdict
from datetime import datetime, timedelta

from .journal import DAY, daytype, local_buckets
from .model import wall_time

SLOTS = 96
HALF_LIFE = 28
HISTORY_DAYS = 180
DAYTYPES = ("weekday", "weekend")
SCHEMA = """
CREATE TABLE IF NOT EXISTS home_rhythms (
    kind TEXT NOT NULL, subject TEXT NOT NULL, computed REAL NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(kind, subject));
"""


def slot(local):
    return local.hour * 4 + local.minute // 15


def slot_time(index):
    return f"{index // 4:02}:{index % 4 * 15:02}"


def summary(label, probabilities, threshold=0.6):
    spans = []
    for kind in DAYTYPES:
        beginning = None
        for i, p in enumerate([*probabilities[kind], 0]):
            if p >= threshold and beginning is None:
                beginning = i
            if p < threshold and beginning is not None:
                spans.append(
                    f"{label}: usually occupied {slot_time(beginning)}–{slot_time(i)} "
                    f"on {kind}s (p≥{threshold:g})"
                )
                beginning = None
    return spans


def sessions(rows):
    """Coalesce overlap, including a sensor mapping revised during a session."""
    end = float("-inf")
    for start, stop in sorted(rows):
        if stop > end:
            yield max(start, end), stop
            end = stop


def probabilities(intervals, today, zone, *, start_day=None):
    """Weighted fraction of each slot occupied, using complete local days.

    A fall-back fold contributes one slot averaged over the repeated quarters.
    A spring-forward slot contributes no observation for that day.
    """
    occupied = defaultdict(lambda: defaultdict(float))
    numerator = {kind: [0.0] * SLOTS for kind in DAYTYPES}
    complete = dict.fromkeys(DAYTYPES, 0.0)
    missing = {kind: defaultdict(float) for kind in DAYTYPES}
    intervals = list(sessions(intervals))
    if start_day is None:
        if not intervals:
            return numerator
        start_day = datetime.fromtimestamp(intervals[0][0], zone).date()
    end = wall_time(today, "00:00", zone)
    for start, stop in intervals:
        for local, seconds in local_buckets(start, min(end, stop), zone, 15):
            occupied[local.date()][slot(local)] += seconds
    day = start_day
    start = wall_time(day, "00:00", zone)
    while day < today:
        weight = 2 ** (-(today - day).days / HALF_LIFE)
        kind = daytype(day)
        complete[kind] += weight
        next_day = day + timedelta(days=1)
        end = wall_time(next_day, "00:00", zone)
        lengths = defaultdict(float)
        if end - start != DAY:
            for local, seconds in local_buckets(start, end, zone, 15):
                lengths[slot(local)] += seconds
            for i in set(range(SLOTS)) - lengths.keys():
                missing[kind][i] += weight
        for i, seconds in occupied.get(day, {}).items():
            numerator[kind][i] += weight * min(1, seconds / lengths.get(i, 900))
        day, start = next_day, end
    result = {}
    for kind in DAYTYPES:
        weights = (complete[kind] - missing[kind][i] for i in range(SLOTS))
        result[kind] = [
            n / d if d > 0 else 0.0 for n, d in zip(numerator[kind], weights, strict=True)
        ]
    return result


def presence(db, now, zone, clear_since):
    today = datetime.fromtimestamp(now, zone).date()
    cutoff = wall_time(today - timedelta(days=HISTORY_DAYS), "00:00", zone)
    intervals = defaultdict(list)
    labels = {}
    for row in db.execute(
        "SELECT room,at,data FROM home_journal WHERE kind='presence' AND at>=? AND at<=?",
        (cutoff, now),
    ):
        data = json.loads(row["data"])
        name = row["room"]
        labels[name] = data["room_label"]
        intervals[name].append(
            (
                max(cutoff, datetime.fromisoformat(data["started"]).timestamp()),
                row["at"],
                data["confidence"],
            )
        )
    for row in db.execute("SELECT * FROM journal_presence WHERE started<?", (now,)):
        name, start = row["room"], row["started"]
        labels[name] = row["label"]
        clear, _ = clear_since.get(name, (now, None))
        quality = "high" if row["detections"] > 1 or clear - start >= 10 else "low"
        intervals[name].append((max(cutoff, start), now, quality))
    return intervals, labels


def rhythm_rows(db, now, presence, zone):
    today = datetime.fromtimestamp(now, zone).date()
    intervals, labels = presence
    rows = []
    for name, history in sorted(intervals.items()):
        high = [(a, b) for a, b, confidence in history if confidence == "high"]
        p = probabilities(high, today, zone)
        rows.append(
            (
                "room",
                name,
                now,
                json.dumps(
                    {
                        "room": name,
                        "label": labels[name],
                        "slots": {k: [round(x, 3) for x in v] for k, v in p.items()},
                        "summary": summary(labels[name], p),
                    }
                ),
            )
        )
    routines = defaultdict(lambda: {kind: [0] * SLOTS for kind in DAYTYPES})
    for row in db.execute(
        "SELECT routine,at,data FROM home_journal WHERE kind='routine' AND at>=? AND at<?",
        (now - 56 * DAY, now),
    ):
        started = json.loads(row["data"]).get("started_at", row["at"])
        local = datetime.fromtimestamp(started, zone)
        routines[row["routine"]][daytype(local)][slot(local)] += 1
    for name, histogram in sorted(routines.items()):
        times = {
            kind: [slot_time(i) for i, count in enumerate(counts) if count and count == max(counts)]
            for kind, counts in histogram.items()
        }
        rows.append(
            (
                "routine",
                name,
                now,
                json.dumps({"routine": name, "typical_times": times, "runs_by_slot": histogram}),
            )
        )
    return rows


class Rhythms:
    def __init__(self, journal):
        self.journal = journal
        self.db = journal.db
        self.db.executescript(SCHEMA)
        self.room_slots = {}

    def replace(self, rows):
        self.db.execute("DELETE FROM home_rhythms")
        self.db.executemany("INSERT INTO home_rhythms VALUES(?,?,?,?)", rows)
        self.room_slots.clear()

    def room_prior(self, room, local):
        if room not in self.room_slots:
            row = self.db.execute(
                "SELECT data FROM home_rhythms WHERE kind='room' AND subject=?", (room,)
            ).fetchone()
            self.room_slots[room] = json.loads(row["data"])["slots"] if row else None
        slots = self.room_slots[room]
        return min(0.6, max(0.05, slots[daytype(local)][slot(local)])) if slots else 0.2

    def list(self, room=None):
        sql = "SELECT * FROM home_rhythms"
        args = ()
        if room:
            sql += " WHERE kind='room' AND subject IN (?,?)"
            args = room, self.journal.canonical_room(room)
        rooms, routines = [], []
        computed = None
        for row in self.db.execute(sql + " ORDER BY subject", args):
            (rooms if row["kind"] == "room" else routines).append(json.loads(row["data"]))
            computed = row["computed"]
        return {"rooms": rooms, "routines": routines, "computed": computed}
