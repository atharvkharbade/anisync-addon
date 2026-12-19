"""Pseudonymous account references for legacy install reporting."""
from hmac import digest

from config import Config


def legacy_uid_ref(uid: str) -> str:
    return digest(Config.SECRET_KEY.encode(), f"legacy-install:{uid}".encode(), "sha256").hex()[:32]
