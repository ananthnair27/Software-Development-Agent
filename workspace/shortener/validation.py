"""Input validation for target URLs."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

from .errors import UnsafeUrl, ValidationError

ALLOWED_SCHEMES = frozenset({"http", "https"})
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet")
_NUMERIC_HOST = re.compile(r"^(0x[0-9a-f]+|\d+)(\.(0x[0-9a-f]+|\d+))*$")


def is_unsafe_host(host: str) -> bool:
    """True for hosts that point (or may point) inside the network."""
    host = host.strip("[]").rstrip(".").lower()
    if host == "localhost" or host.endswith(BLOCKED_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # decimal / hex encoded IPv4 such as 2130706433 or 0x7f000001
        return bool(_NUMERIC_HOST.match(host))
    return not ip.is_global or ip.is_multicast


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
    if parts.username is not None or parts.password is not None:
        raise UnsafeUrl("credentials in URLs are not allowed")
    if is_unsafe_host(parts.hostname):
        raise UnsafeUrl("target host is internal or not publicly routable")
    return url
