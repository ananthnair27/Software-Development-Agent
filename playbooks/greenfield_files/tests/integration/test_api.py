import unittest

from tests.integration.helpers import LiveServer


class ApiIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = LiveServer().__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.srv.__exit__(None, None, None)

    def test_health(self):
        status, _, body = self.srv.call("GET", "/healthz")
        self.assertEqual((status, body), (200, {"status": "ok"}))

    def test_create_redirect_stats_delete(self):
        status, headers, body = self.srv.call("POST", "/api/v1/links", {"url": "https://example.com/x"})
        self.assertEqual(status, 201)
        code = body["code"]
        self.assertTrue(body["short_url"].endswith("/" + code))
        self.assertEqual(headers["Location"], f"/api/v1/links/{code}")

        status, headers, _ = self.srv.call("GET", f"/{code}", headers={"Referer": "https://news.example"})
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "https://example.com/x")

        status, _, stats = self.srv.call("GET", f"/api/v1/links/{code}/stats")
        self.assertEqual(status, 200)
        self.assertEqual(stats["total_clicks"], 1)
        self.assertEqual(stats["top_referrers"][0]["referrer"], "https://news.example")

        self.assertEqual(self.srv.call("DELETE", f"/api/v1/links/{code}")[0], 204)
        self.assertEqual(self.srv.call("GET", f"/{code}")[0], 404)

    def test_validation_errors(self):
        status, _, body = self.srv.call("POST", "/api/v1/links", {"url": "javascript:alert(1)"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_request")
        self.assertEqual(self.srv.call("POST", "/api/v1/links", ["not", "an", "object"])[0], 400)

    def test_unknown_route_and_method(self):
        self.assertEqual(self.srv.call("GET", "/api/v1/nothing/here")[0], 404)
        self.assertEqual(self.srv.call("DELETE", "/healthz")[0], 405)

    def test_request_id_propagated(self):
        _, headers, _ = self.srv.call("GET", "/healthz", headers={"X-Request-ID": "abc123"})
        self.assertEqual(headers["X-Request-ID"], "abc123")


if __name__ == "__main__":
    unittest.main()
