"""Checks that a lookup service answered about the show we asked for."""

import time
from collections import defaultdict, deque

from app.lib.log import get_logger

logger = get_logger("idmap")

# This many wrong answers from one source within this time means the source itself is broken.
_BROKEN_AFTER = 10
_BROKEN_WITHIN_SECONDS = 600
_WARN_AGAIN_SECONDS = 3600
_wrong_answers: dict[str, deque] = defaultdict(lambda: deque(maxlen=_BROKEN_AFTER))
_warned_at: dict[str, float] = {}


class WrongIdError(Exception):
    """A lookup answered about another show than the one asked for."""


def _reject(source: str):
    now = time.monotonic()
    recent = _wrong_answers[source]
    recent.append(now)
    if len(recent) == _BROKEN_AFTER and now - recent[0] <= _BROKEN_WITHIN_SECONDS:
        if now - _warned_at.get(source, -_WARN_AGAIN_SECONDS) >= _WARN_AGAIN_SECONDS:
            _warned_at[source] = now
            logger.error("%s LOOKS BROKEN: its last %d wrong answers came within %d minutes. They were not used.",
                         source, _BROKEN_AFTER, _BROKEN_WITHIN_SECONDS // 60)
    raise WrongIdError


def check_answered_id(source: str, answered, requested) -> None:
    """Reject an answer that names another ID. One that names no ID can't be compared, so it is accepted."""
    if answered and str(answered) != str(requested):
        _reject(source)


def check_arm_answer(data: dict | None, source: str, requested_id: str) -> dict:
    """ARM always names the ID it was asked for, so here a missing ID is wrong too. Empty means unknown to ARM."""
    if not data:
        return {}
    if str(data.get(source)) != str(requested_id):
        _reject("ARM")
    return data
