"""Data models."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional


@dataclass(frozen=True)
class Link:
    id: int
    code: str
    target_url: str
    created_at: datetime
    click_count: int = 0
    expires_at: Optional[datetime] = None

    def is_expired(self, now: datetime) -> bool:
        return self.expires_at is not None and now >= self.expires_at

    def to_dict(self, base_url: str) -> dict:
        return {
            "code": self.code,
            "short_url": f"{base_url.rstrip('/')}/{self.code}",
            "target_url": self.target_url,
            "created_at": self.created_at.isoformat(),
            "click_count": self.click_count,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }
