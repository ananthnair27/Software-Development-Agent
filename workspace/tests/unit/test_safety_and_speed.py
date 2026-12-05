import unittest

from shortener.errors import UnsafeUrl
from shortener.ratelimit import TokenBucketLimiter
from shortener.validation import validate_target_url


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class UnsafeTargetTests(unittest.TestCase):
    def test_blocks_internal_targets(self):
        for url in ["http://127.0.0.1/admin", "http://10.1.2.3/", "http://192.168.0.1", "http://169.254.169.254/latest",
                    "http://[::1]/", "http://localhost:8080", "http://printer.local/", "http://db.internal/",
                    "http://2130706433/", "http://0x7f000001/", "http://0177.0.0.1/", "https://bank.example@evil.example/login"]:
            with self.assertRaises(UnsafeUrl, msg=url):
                validate_target_url(url)

    def test_allows_public_targets(self):
        for url in ["https://example.com/x", "http://8.8.8.8/", "https://sub.domain.example.org:8443/a?b=c"]:
            self.assertEqual(validate_target_url(url), url)


class TokenBucketTests(unittest.TestCase):
    def test_burst_then_refill(self):
        clock = Clock()
        lim = TokenBucketLimiter(3, per_seconds=60, clock=clock)
        self.assertEqual([lim.allow("ip")[0] for _ in range(4)], [True, True, True, False])
        self.assertGreaterEqual(lim.allow("ip")[1], 1)
        clock.t += 20                       # one token refilled (3 per 60 s)
        self.assertTrue(lim.allow("ip")[0])

    def test_clients_are_independent_and_memory_bounded(self):
        lim = TokenBucketLimiter(1, per_seconds=60, max_clients=100)
        self.assertTrue(lim.allow("a")[0])
        self.assertTrue(lim.allow("b")[0])
        for i in range(500):
            lim.allow(f"c{i}")
        self.assertLessEqual(len(lim._buckets), 100)

    def test_invalid_config(self):
        with self.assertRaises(ValueError):
            TokenBucketLimiter(0)


if __name__ == "__main__":
    unittest.main()
