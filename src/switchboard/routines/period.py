"""Compute period boundaries and remember the ones decided by live weather."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache

from .model import wall_time
from .sun import elevation, sun_times

sun_times = lru_cache(maxsize=128)(sun_times)


@dataclass(frozen=True)
class Boundary:
    value: str
    at: float
    basis: str
    predicted: bool = False

    def view(self, zone):
        at = datetime.fromtimestamp(self.at, zone)
        return {
            "value": self.value,
            "starts": at.strftime("%H:%M"),
            "at": at.isoformat(),
            "basis": self.basis,
            "predicted": self.predicted,
        }


def anchored(day, rule, zone, sun):
    if "at" in rule:
        return wall_time(day, rule["at"], zone)
    event = getattr(sun, rule["sun"], None)
    return event.timestamp() + rule["offset_s"] if event else None


def clamp(at, early, late):
    if early is not None:
        at = max(at, early)
    if late is not None:
        at = min(at, late)
    return at


@lru_cache(maxsize=1024)
def crossing(start, end, threshold, dark, zone, location):
    """Predict to one second on the rising or falling half of the solar day."""

    def met(at):
        degrees = elevation(datetime.fromtimestamp(at, zone), *location)
        return degrees < threshold if dark else degrees > threshold

    if met(start):
        return start
    if not met(end):
        return None
    while end - start > 1:
        middle = (start + end) / 2
        if met(middle):
            end = middle
        else:
            start = middle
    return end


class PeriodSchedule:
    def __init__(self, definition, now, zone, location, cover, decisions, *, defer_weather=False):
        self.schedule = definition["schedule"]
        self.now = now
        self.zone = zone
        self.location = location
        self.cover = cover
        self.decisions = decisions
        self.defer_weather = defer_weather
        self.conflicts = {}
        self.today = datetime.fromtimestamp(now, zone).date()

    def boundaries(self, day, *, decide=False, predict=False):
        sun = sun_times(day, *self.location, self.zone) if self.location else None
        results = []
        for index, row in enumerate(self.schedule):
            start = row["start"]
            early = (
                anchored(day, start["earliest"], self.zone, sun) if "earliest" in start else None
            )
            late = anchored(day, start["latest"], self.zone, sun) if "latest" in start else None
            if early is not None and late is not None and early > late:
                self.conflicts[day, index] = {
                    "value": row["value"],
                    "date": day.isoformat(),
                    "problem": "earliest resolves after latest",
                    "earliest": datetime.fromtimestamp(early, self.zone).isoformat(),
                    "latest": datetime.fromtimestamp(late, self.zone).isoformat(),
                }
                continue
            if "dark" in start or "light" in start:
                key = f"{day.isoformat()}:{index}"
                decision = self.decisions.get(key, {})
                if decision is None:
                    continue
                if isinstance(decision, list):
                    at, basis = decision
                    boundary = Boundary(row["value"], at, basis)
                else:
                    boundary = self.light(
                        row["value"], day, start, sun, early, late, predict, decide, key, decision
                    )
                    if (
                        decide
                        and boundary
                        and not boundary.predicted
                        and self.allowed(row, boundary.at)
                    ):
                        self.decisions[key] = [boundary.at, boundary.basis]
            else:
                at = anchored(day, start, self.zone, sun)
                clamped = clamp(at, early, late) if at is not None else late
                basis = (
                    ("clock" if "at" in start else start["sun"])
                    if clamped == at
                    else ("earliest" if clamped == early else "latest")
                )
                boundary = Boundary(row["value"], clamped, basis) if clamped is not None else None
            if boundary and self.allowed(row, boundary.at):
                results.append(boundary)
        return sorted(results, key=lambda boundary: boundary.at)

    def allowed(self, row, at):
        return datetime.fromtimestamp(at, self.zone).weekday() in row["days"]

    def light(self, value, day, rule, sun, early, late, predict, decide, key, decision):
        dark = "dark" in rule
        name = "dark" if dark else "light"
        field = "below" if dark else "above"
        limits = rule[name]
        start = wall_time(day, "00:00", self.zone)
        end = wall_time(day + timedelta(days=1), "00:00", self.zone)
        noon = sun.solar_noon.timestamp() if sun else None
        if noon is not None:
            start, end = (noon, end) if dark else (start, noon)
        start = max(start, early) if early is not None else start
        end = min(end, late) if late is not None else end
        checked = decision.get("checked")
        # A continuously observed window can close without a crossing. A long
        # interruption leaves only the unsampled tail eligible for estimation.
        if late is None and self.now > end and checked is not None and end - checked <= 10:
            if decide:
                self.decisions[key] = None
            return None
        missed = self.now > end and (day < self.today or late is None)
        cover = 50 if self.cover is None or missed else self.cover
        threshold = limits[field] + (limits["cloudy_" + field] - limits[field]) * cover / 100
        if self.location and start <= self.now <= end and not self.defer_weather:
            degrees = elevation(datetime.fromtimestamp(self.now, self.zone), *self.location)
            met = degrees < threshold if dark else degrees > threshold
            if met:
                return Boundary(value, self.now, f"{name}: sun {degrees:.1f}° (cloud {cover:g}%)")
            if decide:
                self.decisions[key] = (
                    None
                    if self.now == end and late is None
                    else {
                        "checked": self.now,
                    }
                )
        if (missed and (not self.defer_weather or day < self.today)) or predict:
            estimate_from = max(start, checked) if checked is not None else start
            hit = (
                crossing(estimate_from, end, threshold, dark, self.zone, self.location)
                if self.location and estimate_from <= end
                else None
            )
            if hit is not None and (missed or hit > self.now):
                return Boundary(
                    value, hit, f"{name}: threshold {threshold:.1f}° (cloud {cover:g}%)", True
                )
        if late is not None and (late <= self.now or predict):
            return Boundary(value, late, "latest", late > self.now)
        return None

    def current(self, *, decide=False):
        candidates = []
        for offset in range(1, -9, -1):
            day = self.today + timedelta(days=offset)
            candidates.extend(b for b in self.boundaries(day, decide=decide) if b.at <= self.now)
            # Offsets may cross a midnight. Once two anchor dates have been
            # checked before the winning local date, older dates cannot win.
            if candidates and day < datetime.fromtimestamp(
                max(b.at for b in candidates), self.zone
            ).date() - timedelta(days=1):
                break
        return max(candidates, key=lambda b: b.at, default=None)

    def view(self):
        candidates = [
            b
            for offset in (-1, 0, 1)
            for b in self.boundaries(self.today + timedelta(days=offset), predict=True)
        ]
        today = sorted(
            (b for b in candidates if datetime.fromtimestamp(b.at, self.zone).date() == self.today),
            key=lambda b: b.at,
        )
        nxt = min((b for b in candidates if b.at > self.now), key=lambda b: b.at, default=None)
        for offset in range(2, 9):
            anchor = self.today + timedelta(days=offset)
            if nxt and anchor > datetime.fromtimestamp(nxt.at, self.zone).date() + timedelta(
                days=1
            ):
                break
            upcoming = [b for b in self.boundaries(anchor, predict=True) if b.at > self.now]
            if nxt:
                upcoming.append(nxt)
            nxt = min(upcoming, key=lambda b: b.at, default=None)
        return {
            "today": [b.view(self.zone) for b in today],
            "next": nxt.view(self.zone) if nxt else None,
            **(
                {
                    "problems": [
                        conflict
                        for (day, _), conflict in self.conflicts.items()
                        if day == self.today
                    ]
                }
                if any(day == self.today for day, _ in self.conflicts)
                else {}
            ),
        }
