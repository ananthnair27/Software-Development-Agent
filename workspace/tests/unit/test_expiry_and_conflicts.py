import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

from shortener.config import Settings
from shortener.errors import AliasConflict, DuplicateCodeError, LinkExpired, ValidationError
from shortener.service import LinkService
from shortener.storage import LinkRepository


class Clock:
    def __init__(self):
        self.now = datetime(2026, 3, 1, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


class AliasConflictRegressionTests(unittest.TestCase):
    """Regression for BUG: duplicate alias returned HTTP 500 (sqlite IntegrityError leaked)."""

    def setUp(self):
        self.repo = LinkRepository(":memory:")
        self.svc = LinkService(self.repo, Settings())

    def test_duplicate_alias_raises_conflict(self):
        self.svc.create_link("https://a.example", "dup")
        with self.assertRaises(AliasConflict):
            self.svc.create_link("https://b.example", "dup")

    def test_repository_raises_domain_error_not_sqlite(self):
        self.repo.insert_link("abc", "https://a.example", datetime.now(timezone.utc))
        with self.assertRaises(DuplicateCodeError):
            self.repo.insert_link("abc", "https://b.example", datetime.now(timezone.utc))
        self.assertFalse(issubclass(DuplicateCodeError, sqlite3.Error))


class ExpiryTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.repo = LinkRepository(":memory:")
        self.svc = LinkService(self.repo, Settings(), clock=self.clock)

    def test_no_ttl_never_expires(self):
        link = self.svc.create_link("https://a.example")
        self.assertIsNone(link.expires_at)
        self.clock.now += timedelta(days=3650)
        self.assertEqual(self.svc.resolve(link.code), "https://a.example")

    def test_expired_link_raises_and_is_not_counted(self):
        link = self.svc.create_link("https://a.example", ttl_seconds=60)
        self.assertEqual(link.expires_at, self.clock.now + timedelta(seconds=60))
        self.assertEqual(self.svc.resolve(link.code), "https://a.example")
        self.clock.now += timedelta(seconds=61)
        with self.assertRaises(LinkExpired):
            self.svc.resolve(link.code)
        self.assertEqual(self.svc.get_stats(link.code)["total_clicks"], 1)

    def test_ttl_validation(self):
        for bad in [0, 59, 365 * 24 * 3600 + 1, "60", 1.5, True]:
            with self.assertRaises(ValidationError, msg=repr(bad)):
                self.svc.create_link("https://a.example", ttl_seconds=bad)

    def test_migration_is_additive(self):
        self.assertEqual(self.repo.schema_version(), 2)
        cols = [r[1] for r in self.repo._conn.execute("PRAGMA table_info(links)")]
        self.assertIn("expires_at", cols)


if __name__ == "__main__":
    unittest.main()
