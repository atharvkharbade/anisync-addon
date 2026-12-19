from dataclasses import dataclass
from enum import Enum


@dataclass(frozen=True)
class TrackerResult:
    status: str
    reason: str | None = None
    raw_status: Enum | None = None
    title: str | None = None

    @classmethod
    def from_status(
        cls,
        raw_status: Enum,
        *,
        reason: str | None = None,
        skipped: bool = False,
        title: str | None = None,
    ) -> "TrackerResult":
        match getattr(raw_status, "name", None):
            case "OK":
                return cls("ok", raw_status=raw_status, title=title)
            case "NULL":
                return cls("skipped", "no update needed", raw_status, title)
            case "NOT_LIST":
                return cls("skipped", "not on list and sync_unlisted off", raw_status, title)
            case _:
                return cls("skipped" if skipped else "fail", reason or "tracker update failed", raw_status, title)
