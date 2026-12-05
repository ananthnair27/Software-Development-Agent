"""Runtime configuration, loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    db_path: str = "shortener.db"
    host: str = "127.0.0.1"
    port: int = 8080
    base_url: str = "http://127.0.0.1:8080"
    code_length: int = 7
    max_url_length: int = 2048
    max_body_bytes: int = 8192
    ip_hash_salt: str = "change-me"
    rate_limit_per_minute: int = 5

    @classmethod
    def from_env(cls) -> "Settings":
        port = int(os.environ.get("SHORTENER_PORT", "8080"))
        host = os.environ.get("SHORTENER_HOST", "127.0.0.1")
        return cls(
            db_path=os.environ.get("SHORTENER_DB", "shortener.db"),
            host=host,
            port=port,
            base_url=os.environ.get("SHORTENER_BASE_URL", f"http://{host}:{port}"),
            code_length=int(os.environ.get("SHORTENER_CODE_LENGTH", "7")),
            ip_hash_salt=os.environ.get("SHORTENER_IP_SALT", "change-me"),
            rate_limit_per_minute=int(os.environ.get("SHORTENER_RATE_LIMIT_PER_MIN", "5")),
        )
