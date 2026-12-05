"""Business logic. No HTTP and no SQL here: easy to unit test."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timezone
from typing import Callable, Optional

from .codes import generate_code, is_valid_alias
from .config import Settings
from .errors import NotFound, ShortenerError, ValidationError
from .models import Link
from .storage import LinkRepository
from .validation import validate_target_url

MAX_CODE_ATTEMPTS = 5


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class LinkService:
    def __init__(self, repo: LinkRepository, settings: Settings,
                 clock: Callable[[], datetime] = _utcnow) -> None:
        self.repo = repo
        self.settings = settings
        self.clock = clock

    def create_link(self, target_url: object, custom_alias: Optional[str] = None) -> Link:
        url = validate_target_url(target_url, self.settings.max_url_length)
        now = self.clock()
        if custom_alias is not None:
            if not isinstance(custom_alias, str) or not is_valid_alias(custom_alias):
                raise ValidationError("alias must be 3-32 chars of [A-Za-z0-9_-] and not reserved")
            return self.repo.insert_link(custom_alias, url, now)
        for _ in range(MAX_CODE_ATTEMPTS):
            try:
                return self.repo.insert_link(generate_code(self.settings.code_length), url, now)
            except sqlite3.IntegrityError:
                continue  # random collision: try a new code
        raise ShortenerError("could not allocate a unique code")

    def get_link(self, code: str) -> Link:
        link = self.repo.get_by_code(code)
        if link is None:
            raise NotFound(f"no link with code '{code}'")
        return link

    def resolve(self, code: str, referrer: Optional[str] = None, user_agent: Optional[str] = None,
                client_ip: Optional[str] = None) -> str:
        """Return the target URL and record a click (raw IP is never stored)."""
        link = self.get_link(code)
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
