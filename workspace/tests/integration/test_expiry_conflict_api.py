import sqlite3
import unittest

from tests.integration.helpers import LiveServer


class ExpiryAndConflictApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = LiveServer().__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.srv.__exit__(None, None, None)

    def test_duplicate_alias_returns_409(self):
        self.assertEqual(self.srv.call("POST", "/api/v1/links", {"url": "https://a.example", "alias": "taken"})[0], 201)
        status, _, body = self.srv.call("POST", "/api/v1/links", {"url": "https://b.example", "alias": "taken"})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "alias_conflict")

    def test_expired_link_returns_410(self):
        status, _, body = self.srv.call("POST", "/api/v1/links", {"url": "https://a.example", "ttl_seconds": 120})
        self.assertEqual(status, 201)
        self.assertIsNotNone(body["expires_at"])
        self.assertEqual(self.srv.call("GET", "/" + body["code"])[0], 302)
        with sqlite3.connect(self.srv.db_path) as db:  # move expiry into the past
            db.execute("UPDATE links SET expires_at = '2000-01-01T00:00:00+00:00' WHERE code = ?", (body["code"],))
        status, _, err = self.srv.call("GET", "/" + body["code"])
        self.assertEqual(status, 410)
        self.assertEqual(err["error"]["code"], "link_expired")

    def test_invalid_ttl_returns_400(self):
        self.assertEqual(self.srv.call("POST", "/api/v1/links", {"url": "https://a.example", "ttl_seconds": 5})[0], 400)


if __name__ == "__main__":
    unittest.main()
