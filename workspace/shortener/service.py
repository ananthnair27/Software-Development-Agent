"""Business logic. No HTTP and no SQL here: easy to unit test."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from .codes import generate_code, is_valid_alias
from .config import Settings
from .errors import (AliasConflict, DuplicateCodeError, LinkExpired, NotFound, ShortenerError,
                     ValidationError)
from .models import Link
from .storage import LinkRepository
from .validation import validate_target_url

MAX_CODE_ATTEMPTS = 5
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 365 * 24 * 3600


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class LinkService:
    def __init__(self, repo: LinkRepository, settings: Settings,
                 clock: Callable[[], datetime] = _utcnow) -> None:
        self.repo = repo
        self.settings = settings
        self.clock = clock

    def create_link(self, target_url: object, custom_alias: Optional[str] = None,
                    ttl_seconds: object = None) -> Link:
        url = validate_target_url(target_url, self.settings.max_url_length)
        now = self.clock()
        expires_at = self._expiry(now, ttl_seconds)
        if custom_alias is not None:
            if not isinstance(custom_alias, str) or not is_valid_alias(custom_alias):
                raise ValidationError("alias must be 3-32 chars of [A-Za-z0-9_-] and not reserved")
            try:
                return self.repo.insert_link(custom_alias, url, now, expires_at)
            except DuplicateCodeError:
                raise AliasConflict(f"alias '{custom_alias}' is already taken") from None
        for _ in range(MAX_CODE_ATTEMPTS):
            try:
                return self.repo.insert_link(generate_code(self.settings.code_length), url, now, expires_at)
            except DuplicateCodeError:
                continue  # random collision: try a new code
        raise ShortenerError("could not allocate a unique code")

    @staticmethod
    def _expiry(now: datetime, ttl_seconds: object) -> Optional[datetime]:
        if ttl_seconds is None:
            return None
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
            raise ValidationError("ttl_seconds must be an integer")
        if not MIN_TTL_SECONDS <= ttl_seconds <= MAX_TTL_SECONDS:
            raise ValidationError(f"ttl_seconds must be between {MIN_TTL_SECONDS} and {MAX_TTL_SECONDS}")
        return now + timedelta(seconds=ttl_seconds)

    def get_link(self, code: str) -> Link:
        link = self.repo.get_by_code(code)
        if link is None:
            raise NotFound(f"no link with code '{code}'")
        return link

    def resolve(self, code: str, referrer: Optional[str] = None, user_agent: Optional[str] = None,
                client_ip: Optional[str] = None) -> str:
        """Return the target URL and record a click (raw IP is never stored)."""
        link = self.get_link(code)
        if link.is_expired(self.clock()):
            raise LinkExpired(f"link '{code}' has expired")
        self.repo.record_click(link.id, _trim(referrer), _trim(user_agent), self._hash_ip(client_ip),
                               self.clock())
        return link.target_url

    def get_stats(self, code: str) -> dict:
        link = self.get_link(code)
        stats = self.repo.click_stats(link.id)
        stats["code"] = link.code
        stats["total_clicks"] = link.click_count
        return stats

    def delete_link(self, code: str) -> None:
        if not self.repo.delete(code):
            raise NotFound(f"no link with code '{code}'")

    def _hash_ip(self, ip: Optional[str]) -> Optional[str]:
        if not ip:
            return None
        return hashlib.sha256((self.settings.ip_hash_salt + ip).encode()).hexdigest()[:16]


def _trim(value: Optional[str], limit: int = 512) -> Optional[str]:
    return value[:limit] if value else None
