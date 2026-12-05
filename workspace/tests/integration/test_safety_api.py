import unittest

from tests.integration.helpers import LiveServer


class SafetyApiTests(unittest.TestCase):
    def test_unsafe_target_rejected(self):
        with LiveServer(rate_limit_per_minute=100) as srv:
            status, _, body = srv.call("POST", "/api/v1/links", {"url": "http://169.254.169.254/latest/meta-data"})
            self.assertEqual(status, 400)
            self.assertEqual(body["error"]["code"], "unsafe_url")
            self.assertEqual(srv.call("POST", "/api/v1/links", {"url": "https://example.com"})[0], 201)

    def test_create_is_rate_limited_with_retry_after(self):
        with LiveServer(rate_limit_per_minute=2) as srv:
            codes = [srv.call("POST", "/api/v1/links", {"url": "https://example.com"})[0] for _ in range(2)]
            self.assertEqual(codes, [201, 201])
            status, headers, body = srv.call("POST", "/api/v1/links", {"url": "https://example.com"})
            self.assertEqual(status, 429)
            self.assertEqual(body["error"]["code"], "rate_limited")
            self.assertGreaterEqual(int(headers["Retry-After"]), 1)
            self.assertEqual(srv.call("GET", "/healthz")[0], 200)   # reads are not limited


if __name__ == "__main__":
    unittest.main()
