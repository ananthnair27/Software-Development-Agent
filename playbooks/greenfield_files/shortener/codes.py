"""Short-code generation and alias rules."""

from __future__ import annotations

import re
import secrets

ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,32}$")
RESERVED = frozenset({"api", "healthz", "readyz", "metrics", "admin", "static"})


def generate_code(length: int = 7) -> str:
    """Return a cryptographically random base62 code (62^7 ~ 3.5e12 space)."""
    if length < 4:
        raise ValueError("code length must be >= 4")
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def is_valid_alias(alias: str) -> bool:
    return bool(ALIAS_PATTERN.match(alias)) and alias.lower() not in RESERVED
