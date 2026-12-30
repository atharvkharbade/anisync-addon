"""Checks that a lookup service answered about the show we asked for."""


class WrongIdError(Exception):
    """A lookup answered about another show than the one asked for."""


def check_answered_id(answered, requested) -> None:
    """Reject an answer that names another ID. One that names no ID can't be compared, so it is accepted."""
    if answered and str(answered) != str(requested):
        raise WrongIdError


def check_arm_answer(data: dict | None, source: str, requested_id: str) -> dict:
    """ARM always names the ID it was asked for, so here a missing ID is wrong too. Empty means unknown to ARM."""
    if not data:
        return {}
    if str(data.get(source)) != str(requested_id):
        raise WrongIdError
    return data
