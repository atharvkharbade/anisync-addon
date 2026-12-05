from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


@dataclass(frozen=True)
class ReleaseDate:
    at: datetime
    exact: bool = True
    original: str | None = None

    def isoformat(self) -> str:
        return self.original or self.at.isoformat().replace("+00:00", "Z")

    def precedes(self, other: "ReleaseDate") -> bool:
        if self.exact and other.exact:
            return self.at < other.at
        return self.at.date() < other.at.date()

    def matches(self, at: datetime) -> bool:
        if self.exact:
            return abs(self.at - at) <= timedelta(hours=12)
        return abs((self.at.date() - at.date()).days) <= 1


def as_utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def normalize_release_time_source(value: str | None) -> str:
    return "earliest" if value == "earliest" else "broadcast"


def _nearest_anchor(episode, rows, dates, premiere):
    for previous in range(episode - 1, max(0, episode - 4), -1):
        baseline = dates.get(previous)
        if not baseline:
            continue
        row = rows.get(previous)
        if row and row["kind"] == "time":
            return previous if baseline.matches(as_utc(row["at"])) else 0
        if previous == 1 and premiere and baseline.matches(as_utc(premiere)):
            return 1
    return 0


def _matches_neighbour(row, episode, at, dates):
    for neighbour in (episode - 1, episode + 1):
        baseline = dates.get(neighbour)
        if baseline and baseline.matches(at):
            if not (row.get("batch") and row["batch_start"] <= neighbour <= row["batch_end"]):
                return True
    return False


def _best_time(candidates):
    if not candidates:
        return None
    nearest = max(anchor for anchor, _ in candidates)
    times = [at for anchor, at in candidates if anchor == nearest]
    return min(times) if max(times) - min(times) <= timedelta(hours=12) else None


def schedule_overrides(rows, dates, source, now):
    """Return exact updates and delay values keyed by the page's episode number."""
    by_route = defaultdict(dict)
    for row in rows:
        if row["air_type"] in {"raw", "sub"}:
            by_route[row["route"], row["air_type"]][row["episode"]] = row

    times = defaultdict(list)
    delays = defaultdict(list)
    for (route, air_type), episodes in by_route.items():
        if source == "broadcast" and air_type == "sub" and (route, "raw") in by_route:
            continue
        for episode, row in episodes.items():
            if episode not in dates:
                continue
            anchor = _nearest_anchor(episode, episodes, dates, row.get("premiere"))
            if row["kind"] == "delayed":
                if anchor:
                    until = as_utc(row["until"]) if row.get("until") else None
                    delays[episode].append((anchor, until if until and until > now else None))
                continue
            if row.get("evidence_only"):
                continue
            at = as_utc(row["at"])
            baseline = dates[episode]
            if (baseline and baseline.matches(at)) or (anchor and not _matches_neighbour(row, episode, at, dates)):
                times[episode, air_type].append((anchor, at))

    overrides = {}
    for episode in dates:
        raw = _best_time(times.get((episode, "raw")))
        sub = _best_time(times.get((episode, "sub")))
        if raw or sub:
            at = min(raw, sub) if source == "earliest" and raw and sub else raw or sub
            overrides[episode] = (ReleaseDate(at), False)
        elif candidates := delays.get(episode):
            nearest = max(anchor for anchor, _ in candidates)
            resume_dates = {until.date() if until else None for anchor, until in candidates if anchor == nearest}
            resume = next(iter(resume_dates)) if len(resume_dates) == 1 else None
            delay_date = ReleaseDate(datetime.combine(resume, datetime.min.time(), UTC), False) if resume else None
            overrides[episode] = (delay_date, True)
    return overrides
