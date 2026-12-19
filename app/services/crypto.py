"""Symmetric authenticated encryption for credentials using Fernet (AES-128-CBC + HMAC-SHA256)."""
import base64
import hashlib
from cryptography.fernet import Fernet
from config import Config


def _get_fernet() -> Fernet:
    secret = (Config.SECRET_KEY or "anisync-fallback-secret-key").encode("utf-8")
    derived_key = base64.urlsafe_b64encode(hashlib.sha256(secret).digest())
    return Fernet(derived_key)


def encrypt_credential(value: str) -> str:
    """Encrypt a plaintext credential (e.g. password) into a URL-safe base64 string."""
    if not value:
        return ""
    return _get_fernet().encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_credential(encrypted_value: str) -> str:
    """Decrypt an encrypted credential string back to plaintext."""
    if not encrypted_value:
        return ""
    try:
        return _get_fernet().decrypt(encrypted_value.encode("utf-8")).decode("utf-8")
    except Exception:
        return ""
