"""Input validation for target URLs."""

from __future__ import annotations

from urllib.parse import urlsplit

from .errors import ValidationError

ALLOWED_SCHEMES = frozenset({"http", "https"})


def validate_target_url(url: object, max_length: int = 2048) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ValidationError("'url' must be a non-empty string")
    url = url.strip()
    if len(url) > max_length:
        raise ValidationError(f"'url' exceeds {max_length} characters")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValidationError("'url' contains whitespace or control characters")
    parts = urlsplit(url)
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise ValidationError("only http and https URLs are allowed")
    if not parts.hostname:
        raise ValidationError("'url' must include a host")
    return url
