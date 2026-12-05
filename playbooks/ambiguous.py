"""Scenario 3 - Ambiguous: "Make the short links safer and faster."

The requirement has no measurable target. The requirements agent turns each
vague word into an explicit, high-impact assumption with a safe default; a human
confirms them (checkpoint). Answers can be revised later (`asdlc revise`), which
re-plans only the affected stages.
"""

from .base import BasePlaybook

DEFAULTS = {
    "safety_scope": "Reject unsafe targets (private/loopback/link-local IPs, localhost-style names, credentials in "
                    "URL) and rate-limit link creation per client",
    "rate_limit_per_minute": 20,
    "faster_scope": "cache",
    "dns_resolution": "No DNS resolution at create time; literal IPs and internal names only",
}


def _answers(ctx) -> dict:
    return {**DEFAULTS, **ctx.options.get("answers", {})}


def _cache_enabled(ctx) -> bool:
    first_word = str(_answers(ctx)["faster_scope"]).strip().lower().split(" ")[0].strip(",.;:-")
    return first_word not in ("none", "no", "skip", "defer", "deferred")


RATELIMIT_PY = '''"""Per-client token-bucket rate limiter: in-process, thread-safe, bounded memory."""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from typing import Callable


class TokenBucketLimiter:
    def __init__(self, capacity: int, per_seconds: float = 60.0, max_clients: int = 10_000,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if capacity <= 0 or per_seconds <= 0:
            raise ValueError("capacity and per_seconds must be positive")
        self.capacity = capacity
        self.refill_per_second = capacity / per_seconds
        self.max_clients = max_clients
        self.clock = clock
        self._buckets: "OrderedDict[str, tuple[float, float]]" = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, key: str) -> tuple[bool, int]:
        """Consume one token for `key`. Returns (allowed, retry_after_seconds)."""
        with self._lock:
            now = self.clock()
            tokens, last = self._buckets.pop(key, (float(self.capacity), now))
            tokens = min(float(self.capacity), tokens + (now - last) * self.refill_per_second)
            if tokens >= 1.0:
                tokens -= 1.0
                allowed, retry_after = True, 0
            else:
                allowed = False
                retry_after = max(1, math.ceil((1.0 - tokens) / self.refill_per_second))
            self._buckets[key] = (tokens, now)          # most recently used at the end
            while len(self._buckets) > self.max_clients:  # bounded memory (LRU eviction)
                self._buckets.popitem(last=False)
            return allowed, retry_after
'''

CACHE_PY = '''"""Small thread-safe LRU cache with per-entry TTL for redirect lookups."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Optional


class TTLCache:
    def __init__(self, max_entries: int = 10_000, ttl_seconds: float = 60.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.max_entries, self.ttl, self.clock = max_entries, ttl_seconds, clock
        self._data: "OrderedDict[str, tuple[float, Any]]" = OrderedDict()
        self._lock = threading.Lock()
        self.hits = self.misses = 0

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            item = self._data.get(key)
            if item is None or item[0] < self.clock():
                self._data.pop(key, None)
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return item[1]

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            self._data[key] = (self.clock() + self.ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)

    def invalidate(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)
'''


def unit_tests(cache: bool) -> str:
    cache_tests = '''

class TTLCacheTests(unittest.TestCase):
    def test_hit_expiry_and_lru(self):
        clock = Clock()
        c = TTLCache(max_entries=2, ttl_seconds=10, clock=clock)
        c.put("a", 1)
        self.assertEqual(c.get("a"), 1)
        clock.t += 11
        self.assertIsNone(c.get("a"))
        c.put("a", 1); c.put("b", 2); c.get("a"); c.put("c", 3)
        self.assertIsNone(c.get("b"))      # least recently used evicted
        self.assertEqual(c.get("a"), 1)

    def test_delete_invalidates_redirect_cache(self):
        svc = LinkService(LinkRepository(":memory:"), Settings())
        link = svc.create_link("https://a.example")
        svc.resolve(link.code)              # warms the cache
        svc.delete_link(link.code)
        with self.assertRaises(NotFound):
            svc.resolve(link.code)
''' if cache else ""
    imports = ("from shortener.cache import TTLCache\nfrom shortener.config import Settings\n"
               "from shortener.errors import NotFound, UnsafeUrl\nfrom shortener.service import LinkService\n"
               "from shortener.storage import LinkRepository\n") if cache else "from shortener.errors import UnsafeUrl\n"
    return f'''import unittest

{imports}from shortener.ratelimit import TokenBucketLimiter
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
            lim.allow(f"c{{i}}")
        self.assertLessEqual(len(lim._buckets), 100)

    def test_invalid_config(self):
        with self.assertRaises(ValueError):
            TokenBucketLimiter(0)
{cache_tests}

if __name__ == "__main__":
    unittest.main()
'''


INTEGRATION_TESTS = '''import unittest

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
'''


class Playbook(BasePlaybook):
    requirement = "Make the short links safer and faster."
    version = "1.2.0"

    @property
    def features(self):
        return ["Create short links (random code or custom alias), optional expiry (ttl_seconds)",
                "Unsafe target protection: internal/loopback/link-local IPs, internal host names, credentials in URL",
                "Per-client rate limiting on link creation (429 + Retry-After)",
                "302 redirect with click tracking; analytics without raw IPs", "Health probe, request IDs, JSON logs"]

    changes = ["Reject unsafe target URLs (SSRF / phishing patterns) with 400 unsafe_url",
               "Per-client token-bucket rate limiting on POST /api/v1/links (429 + Retry-After)"]
    tradeoffs = [
        "In-process token bucket is per replica; with N replicas the effective limit is N x limit. Production: "
        "shared limiter (Redis / API gateway policy).",
        "No DNS resolution when a link is created (fast, no network calls), so a public name that resolves to a "
        "private IP is not caught: accepted risk A4, mitigated by egress controls on any URL-fetching component.",
        "'Faster' is deferred or solved with a local cache depending on the human answer: a per-node cache cannot "
        "be invalidated by other nodes, so it conflicts with expiry/delete correctness.",
    ]

    def requirements(self, payload, ctx):
        ans = _answers(ctx)
        rate = int(ans["rate_limit_per_minute"])
        cache = _cache_enabled(ctx)
        functional = [
            {"id": "FR-1", "text": "Reject target URLs pointing to private/loopback/link-local/reserved IPs, "
                                   "localhost/.local/.internal names, numeric-encoded IPv4, or containing "
                                   "credentials (user@host): 400 unsafe_url."},
            {"id": "FR-2", "text": f"Limit link creation to {rate} requests per minute per client; excess -> 429 "
                                   "rate_limited with Retry-After. Redirects and reads are not limited."},
        ]
        acceptance = [
            {"id": "AC-1", "covers": ["FR-1"], "text": "POST http://169.254.169.254/... -> 400 unsafe_url; "
                                                       "https://example.com -> 201."},
            {"id": "AC-2", "covers": ["FR-2"], "text": f"Request {rate + 1} within a minute -> 429 with Retry-After >= 1."},
        ]
        if cache:
            functional.append({"id": "FR-3", "text": "Redirect lookups are served from an in-process LRU cache "
                                                     "(10k entries, 60 s TTL); delete invalidates the entry."})
            acceptance.append({"id": "AC-3", "covers": ["FR-3"], "text": "Second redirect of a code does not hit "
                                                                         "the DB; deleted link -> 404 immediately."})
        return {
            "title": "Safer and faster short links",
            "summary": "Ambiguous request normalised into concrete, testable controls. 'Safer' = abuse and SSRF-style "
                       "protections; 'faster' = " + ("local redirect cache." if cache else
                                                      "deferred (no change in this iteration)."),
            "functional": functional,
            "nonfunctional": [
                {"id": "NFR-1", "text": "Limiter and cache memory bounded (LRU eviction); thread-safe."},
                {"id": "NFR-2", "text": "No new third-party dependencies."},
                {"id": "NFR-3", "text": "Existing API behaviour unchanged for valid public URLs."},
            ],
            "acceptance": acceptance,
            "assumptions": [
                {"id": "A1", "key": "safety_scope", "impact": "high", "question": "What does 'safer' cover?",
                 "default": DEFAULTS["safety_scope"]},
                {"id": "A2", "key": "rate_limit_per_minute", "impact": "high",
                 "question": "What creation rate limit per client per minute?", "default": DEFAULTS["rate_limit_per_minute"]},
                {"id": "A3", "key": "faster_scope", "impact": "high", "question": "What does 'faster' mean and how?",
                 "default": "In-process LRU redirect cache (60 s TTL) -> answer 'cache' or 'none'"},
                {"id": "A4", "key": "dns_resolution", "impact": "medium",
                 "question": "Resolve DNS at create time to catch names pointing to private IPs?",
                 "default": DEFAULTS["dns_resolution"]},
            ],
            "out_of_scope": ["URL reputation feeds / malware scanning", "Authentication"] +
                            ([] if cache else ["Redirect caching (deferred to a shared Redis cache)"]),
            "entities": ["validate_target_url", "create_link", "resolve", "delete_link", "Settings"],
            "security_sensitive": True,
            "data_changes": False,
        }

    def design(self, payload, ctx):
        cache = _cache_enabled(ctx)
        comps = [
            {"name": "validation", "responsibility": "unsafe host / IP / credential detection", "satisfies": ["FR-1"]},
            {"name": "ratelimit (new)", "responsibility": "token bucket per client, bounded LRU", "satisfies": ["FR-2"]},
            {"name": "api", "responsibility": "apply limiter to POST only; 429 + Retry-After", "satisfies": ["FR-2"]},
            {"name": "config", "responsibility": "rate limit + cache settings from env", "satisfies": ["FR-2"]},
        ]
        decisions = [
            {"title": "Validate the URL syntactically, no DNS lookup",
             "rationale": "Deterministic, fast, no network dependency in the write path (assumption A4).",
             "alternatives": ["resolve DNS and check every A/AAAA record", "external URL reputation API"]},
            {"title": "Token bucket keyed by socket peer address",
             "rationale": "Allows short bursts, smooth refill; X-Forwarded-For is spoofable so it is not trusted "
                          "unless a trusted proxy is configured.",
             "alternatives": ["fixed window counter", "API gateway policy only"]},
        ]
        risks = [
            {"level": "medium", "risk": "Per-replica limiter (N replicas = N x limit)",
             "mitigation": "Document; move to Redis/APIM rate-limit policy when scaled out."},
            {"level": "medium", "risk": "DNS-based SSRF bypass (public name -> private IP)",
             "mitigation": "Accepted (A4); egress firewall for any component that fetches URLs."},
        ]
        if cache:
            comps.append({"name": "cache (new)", "responsibility": "LRU+TTL redirect cache in service",
                          "satisfies": ["FR-3"]})
            decisions.append({"title": "In-process LRU cache for redirect lookups",
                              "rationale": "Removes a DB read from the hot path.",
                              "alternatives": ["Redis", "no cache (index already fast)"]})
            risks.append({"level": "medium", "risk": "Stale cache after out-of-band changes (expiry edits, other "
                                                     "replicas deleting)",
                          "mitigation": "Short TTL (60 s) + invalidate on local delete."})
        return {"components": comps, "decisions": decisions, "risks": risks,
                "api_changes": ["POST /api/v1/links: new 429 response (Retry-After) and 400 unsafe_url"],
                "data_changes": ["none"]}

    def planner(self, payload, ctx):
        cache = _cache_enabled(ctx)
        tasks = [
            {"id": "T1", "title": "Errors: UnsafeUrl (400), RateLimited (429 + Retry-After)", "files": ["shortener/errors.py"],
             "deps": [], "risk": "low", "covers": ["FR-1", "FR-2"], "kind": "code"},
            {"id": "T2", "title": "Unsafe target detection", "files": ["shortener/validation.py"], "deps": ["T1"],
             "risk": "medium", "covers": ["FR-1"], "kind": "code"},
            {"id": "T3", "title": "Token bucket limiter module", "files": ["shortener/ratelimit.py"], "deps": [],
             "risk": "low", "covers": ["FR-2"], "kind": "code"},
            {"id": "T4", "title": "Config: rate limit (+ cache) settings", "files": ["shortener/config.py"], "deps": [],
             "risk": "medium", "covers": ["FR-2"], "kind": "code"},
            {"id": "T5", "title": "API: limit POST, map Retry-After header", "files": ["shortener/api.py"],
             "deps": ["T1", "T3", "T4"], "risk": "medium", "covers": ["FR-2"], "kind": "code"},
        ]
        test_deps = ["T2", "T3"]
        if cache:
            tasks += [
                {"id": "T6", "title": "TTL/LRU cache module", "files": ["shortener/cache.py"], "deps": [],
                 "risk": "low", "covers": ["FR-3"], "kind": "code"},
                {"id": "T7", "title": "Service: cached redirect lookup + invalidation", "files": ["shortener/service.py"],
                 "deps": ["T4", "T6"], "risk": "medium", "covers": ["FR-3"], "kind": "code"},
            ]
            test_deps += ["T7"]
        tasks += [
            {"id": "T8", "title": "Unit tests", "files": ["tests/unit/test_safety_and_speed.py"], "deps": test_deps,
             "risk": "low", "covers": ["FR-1", "FR-2"] + (["FR-3"] if cache else []), "kind": "test"},
            {"id": "T9", "title": "Integration tests (unsafe URL, 429)", "files": ["tests/integration/test_safety_api.py"],
             "deps": ["T2", "T5"], "risk": "low", "covers": ["FR-1", "FR-2"], "kind": "test"},
            {"id": "T10", "title": "OpenAPI: 429 + unsafe_url", "files": ["openapi.yaml"], "deps": ["T5"], "risk": "low",
             "covers": [], "kind": "docs"},
        ]
        return {"tasks": tasks}

    def threat_model(self, payload, ctx):
        cache = _cache_enabled(ctx)
        threats = [
            {"threat": "Short links pointing at internal services / cloud metadata (SSRF via link previewers)",
             "stride": "Information disclosure", "severity": "high", "mitigation": "block internal targets", "task": "T2"},
            {"threat": "Credentialed URLs used for phishing (https://bank@evil)", "stride": "Spoofing",
             "severity": "medium", "mitigation": "reject userinfo in URL", "task": "T2"},
            {"threat": "Link-creation flooding / spam campaigns", "stride": "Denial of service", "severity": "high",
             "mitigation": "per-client token bucket on POST", "task": "T5"},
            {"threat": "Limiter memory exhaustion with many client keys", "stride": "Denial of service",
             "severity": "medium", "mitigation": "LRU-bounded bucket table", "task": "T3"},
            {"threat": "X-Forwarded-For spoofing to bypass limits", "stride": "Spoofing", "severity": "medium",
             "mitigation": "key on socket peer; trusted proxy config later", "task": None,
             "accepted_by": "design decision (documented)"},
            {"threat": "DNS rebinding / public name resolving to private IP", "stride": "Elevation of privilege",
             "severity": "medium", "mitigation": "egress controls", "task": None, "accepted_by": "assumption A4"},
        ]
        if cache:
            threats.append({"threat": "Cache serves deleted or expired links", "stride": "Tampering",
                            "severity": "medium", "mitigation": "TTL + invalidate on delete", "task": "T7"})
        return {"threats": threats}

    def edits(self, ctx):
        ans = _answers(ctx)
        rate = int(ans["rate_limit_per_minute"])
        cache = _cache_enabled(ctx)
        cfg_fields = f"    rate_limit_per_minute: int = {rate}\n"
        cfg_env = f'            rate_limit_per_minute=int(os.environ.get("SHORTENER_RATE_LIMIT_PER_MIN", "{rate}")),\n'
        if cache:
            cfg_fields += "    redirect_cache_size: int = 10_000\n    redirect_cache_ttl_seconds: float = 60.0\n"
        e = {
            "T1": [{"path": "shortener/errors.py", "op": "append", "content": '''

class UnsafeUrl(ValidationError):
    error_code = "unsafe_url"


class RateLimited(ShortenerError):
    http_status = 429
    error_code = "rate_limited"

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"too many requests, retry after {retry_after}s")
        self.headers = {"Retry-After": str(retry_after)}
'''}],
            "T2": [
                {"path": "shortener/validation.py", "op": "replace", "find": "from urllib.parse import urlsplit\n\n"
                 "from .errors import ValidationError\n",
                 "content": "import ipaddress\nimport re\nfrom urllib.parse import urlsplit\n\n"
                            "from .errors import UnsafeUrl, ValidationError\n"},
                {"path": "shortener/validation.py", "op": "replace",
                 "find": 'ALLOWED_SCHEMES = frozenset({"http", "https"})\n',
                 "content": 'ALLOWED_SCHEMES = frozenset({"http", "https"})\n'
                            'BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet")\n'
                            '_NUMERIC_HOST = re.compile(r"^(0x[0-9a-f]+|\\d+)(\\.(0x[0-9a-f]+|\\d+))*$")\n\n\n'
                            'def is_unsafe_host(host: str) -> bool:\n'
                            '    """True for hosts that point (or may point) inside the network."""\n'
                            '    host = host.strip("[]").rstrip(".").lower()\n'
                            '    if host == "localhost" or host.endswith(BLOCKED_SUFFIXES):\n'
                            '        return True\n'
                            '    try:\n'
                            '        ip = ipaddress.ip_address(host)\n'
                            '    except ValueError:\n'
                            '        # decimal / hex encoded IPv4 such as 2130706433 or 0x7f000001\n'
                            '        return bool(_NUMERIC_HOST.match(host))\n'
                            '    return not ip.is_global or ip.is_multicast\n'},
                {"path": "shortener/validation.py", "op": "replace",
                 "find": '        raise ValidationError("\'url\' must include a host")\n    return url\n',
                 "content": '        raise ValidationError("\'url\' must include a host")\n'
                            '    if parts.username is not None or parts.password is not None:\n'
                            '        raise UnsafeUrl("credentials in URLs are not allowed")\n'
                            '    if is_unsafe_host(parts.hostname):\n'
                            '        raise UnsafeUrl("target host is internal or not publicly routable")\n'
                            '    return url\n'},
            ],
            "T3": [{"path": "shortener/ratelimit.py", "op": "create", "content": RATELIMIT_PY}],
            "T4": [
                {"path": "shortener/config.py", "op": "replace", "find": '    ip_hash_salt: str = "change-me"\n\n',
                 "content": '    ip_hash_salt: str = "change-me"\n' + cfg_fields + "\n"},
                {"path": "shortener/config.py", "op": "replace",
                 "find": '            ip_hash_salt=os.environ.get("SHORTENER_IP_SALT", "change-me"),\n',
                 "content": '            ip_hash_salt=os.environ.get("SHORTENER_IP_SALT", "change-me"),\n' + cfg_env},
            ],
            "T5": [
                {"path": "shortener/api.py", "op": "replace",
                 "find": "from .errors import ShortenerError, ValidationError\n",
                 "content": "from .errors import RateLimited, ShortenerError, ValidationError\nfrom .ratelimit import TokenBucketLimiter\n"},
                {"path": "shortener/api.py", "op": "replace",
                 "find": "        self.service = service\n        self.settings = settings\n\n    def health",
                 "content": "        self.service = service\n        self.settings = settings\n"
                            "        self.create_limiter = TokenBucketLimiter(settings.rate_limit_per_minute, per_seconds=60)\n\n"
                            "    def health"},
                {"path": "shortener/api.py", "op": "replace",
                 "find": "    def create_link(self, req: \"Request\") -> ApiResponse:\n        body = req.json()\n",
                 "content": "    def create_link(self, req: \"Request\") -> ApiResponse:\n"
                            "        allowed, retry_after = self.create_limiter.allow(req.client_ip)\n"
                            "        if not allowed:\n            raise RateLimited(retry_after)\n"
                            "        body = req.json()\n"},
                {"path": "shortener/api.py", "op": "replace",
                 "find": '                resp = ApiResponse(exc.http_status, {"error": {"code": exc.error_code, "message": exc.message}})\n',
                 "content": '                resp = ApiResponse(exc.http_status, {"error": {"code": exc.error_code, "message": exc.message}},\n'
                            '                                   getattr(exc, "headers", None))\n'},
            ],
            "T8": [{"path": "tests/unit/test_safety_and_speed.py", "op": "create", "content": unit_tests(cache)}],
            "T9": [{"path": "tests/integration/test_safety_api.py", "op": "create", "content": INTEGRATION_TESTS}],
            "T10": [
                {"path": "openapi.yaml", "op": "replace", "find": "  version: 1.1.0\n", "content": "  version: 1.2.0\n"},
                {"path": "openapi.yaml", "op": "replace", "find": '        "409": {description: Alias already taken}\n',
                 "content": '        "409": {description: Alias already taken}\n'
                            '        "429": {description: "Too many requests (see Retry-After header)"}\n'},
                {"path": "openapi.yaml", "op": "replace",
                 "find": '        "400": {description: Invalid URL or alias, ',
                 "content": '        "400": {description: "Invalid URL or alias; unsafe_url for internal targets", '},
            ],
        }
        if cache:
            e["T6"] = [{"path": "shortener/cache.py", "op": "create", "content": CACHE_PY}]
            e["T7"] = [
                {"path": "shortener/service.py", "op": "replace", "find": "from .codes import generate_code, is_valid_alias\n",
                 "content": "from .cache import TTLCache\nfrom .codes import generate_code, is_valid_alias\n"},
                {"path": "shortener/service.py", "op": "replace",
                 "find": "        self.clock = clock\n\n    def create_link",
                 "content": "        self.clock = clock\n        self.redirect_cache = TTLCache(settings.redirect_cache_size,\n"
                            "                                       settings.redirect_cache_ttl_seconds)\n\n    def create_link"},
                {"path": "shortener/service.py", "op": "replace",
                 "find": "        link = self.get_link(code)\n        if link.is_expired(self.clock()):",
                 "content": "        link = self.redirect_cache.get(code)\n        if link is None:\n"
                            "            link = self.get_link(code)\n            self.redirect_cache.put(code, link)\n"
                            "        if link.is_expired(self.clock()):"},
                {"path": "shortener/service.py", "op": "replace",
                 "find": "    def delete_link(self, code: str) -> None:\n",
                 "content": "    def delete_link(self, code: str) -> None:\n        self.redirect_cache.invalidate(code)\n"},
            ]
        return e
