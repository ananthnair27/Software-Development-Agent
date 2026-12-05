import unittest
from datetime import datetime, timedelta, timezone

from shortener.config import Settings
from shortener.errors import NotFound, ValidationError
from shortener.service import LinkService
from shortener.storage import LinkRepository


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


class LinkServiceTests(unittest.TestCase):
    def setUp(self):
        self.repo = LinkRepository(":memory:")
        self.clock = FakeClock()
        self.svc = LinkService(self.repo, Settings(), clock=self.clock)

    def tearDown(self):
        self.repo.close()

    def test_create_and_get(self):
        link = self.svc.create_link("https://example.com")
        self.assertEqual(self.svc.get_link(link.code).target_url, "https://example.com")

    def test_custom_alias(self):
        link = self.svc.create_link("https://example.com", "promo")
        self.assertEqual(link.code, "promo")

    def test_invalid_alias(self):
        with self.assertRaises(ValidationError):
            self.svc.create_link("https://example.com", "a")

    def test_resolve_records_click_without_raw_ip(self):
        link = self.svc.create_link("https://example.com")
        self.assertEqual(self.svc.resolve(link.code, "https://ref.example", "ua", "10.0.0.1"),
                         "https://example.com")
        stats = self.svc.get_stats(link.code)
        self.assertEqual(stats["total_clicks"], 1)
        self.assertEqual(stats["unique_visitors"], 1)
        self.assertEqual(stats["top_referrers"][0]["referrer"], "https://ref.example")
        stored = self.repo._conn.execute("SELECT ip_hash FROM clicks").fetchone()[0]
        self.assertNotIn("10.0.0.1", stored)

    def test_stats_by_day(self):
        link = self.svc.create_link("https://example.com")
        self.svc.resolve(link.code)
        self.clock.advance(days=1)
        self.svc.resolve(link.code)
        self.svc.resolve(link.code)
        stats = self.svc.get_stats(link.code)
        self.assertEqual(stats["clicks_by_day"], {"2026-01-01": 1, "2026-01-02": 2})
        self.assertEqual(stats["top_referrers"], [{"referrer": "(direct)", "clicks": 3}])

    def test_delete(self):
        link = self.svc.create_link("https://example.com")
        self.svc.delete_link(link.code)
        with self.assertRaises(NotFound):
            self.svc.get_link(link.code)
        with self.assertRaises(NotFound):
            self.svc.delete_link(link.code)

    def test_unknown_code(self):
        with self.assertRaises(NotFound):
            self.svc.resolve("nope123")


if __name__ == "__main__":
    unittest.main()
