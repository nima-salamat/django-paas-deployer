"""Service secret storage.

Secrets are encrypted at rest with a stable key independent of routine Django
signing-key changes. The default remains SECRET_KEY for backward compatibility.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re

from django.conf import settings
from cryptography.fernet import Fernet


# Docker Compose historically interpolated unquoted $NAME references in .env
# values. The env normalizer now preserves those characters literally. Keep a
# read-only compatibility candidate for ciphertext created before normalization
# when the referenced variable was undefined (Compose replaced it with "").
_COMPOSE_VARIABLE_RE = re.compile(
    r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)"
)


def _fernet_for_seed(seed: str) -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(seed.encode("utf-8")).digest())
    return Fernet(key)


def _fernet() -> Fernet:
    """Return the primary Fernet instance used for all new ciphertext."""
    seed = str(settings.SERVICE_SECRET_ENCRYPTION_KEY)
    return _fernet_for_seed(seed)


def _legacy_compose_interpolated_seed(seed: str) -> str:
    """Approximate legacy Compose interpolation for simple $NAME references."""
    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token == "$$":
            return "$"
        name = match.group(1) or match.group(2)
        return os.environ.get(name, "")

    return _COMPOSE_VARIABLE_RE.sub(replace, seed)


def _decryption_fernets() -> list[Fernet]:
    """Return current and narrowly scoped legacy key candidates, without duplicates."""
    seeds = [
        str(settings.SERVICE_SECRET_ENCRYPTION_KEY),
        str(settings.SECRET_KEY),
        _legacy_compose_interpolated_seed(str(settings.SECRET_KEY)),
    ]
    unique: list[str] = []
    for seed in seeds:
        if seed and seed not in unique:
            unique.append(seed)
    return [_fernet_for_seed(seed) for seed in unique]


def encrypt_secret(value: str) -> str:
    return _fernet().encrypt(str(value).encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str) -> str:
    if not ciphertext:
        return ""
    try:
        payload = str(ciphertext).encode("ascii")
        last_error: Exception | None = None
        for fernet in _decryption_fernets():
            try:
                return fernet.decrypt(payload).decode("utf-8")
            except Exception as exc:
                last_error = exc
        raise ValueError(
            "Service secret cannot be decrypted with the configured or legacy-compatible encryption keys."
        ) from last_error
    except ValueError as exc:
        if "Service secret cannot be decrypted" in str(exc):
            raise
        raise ValueError(
            "Service secret cannot be decrypted with the configured or legacy-compatible encryption keys."
        ) from exc
    except Exception as exc:
        raise ValueError(
            "Service secret cannot be decrypted with the configured or legacy-compatible encryption keys."
        ) from exc
