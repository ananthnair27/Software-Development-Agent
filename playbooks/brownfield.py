"""Scenario 2 - Brownfield: add link expiry (feature) + fix alias-collision 500 (bug) + refactor."""

from .base import BasePlaybook

UNIT_TESTS = '''import sqlite3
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
'''

INTEGRATION_TESTS = '''import sqlite3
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
'''


class Playbook(BasePlaybook):
    requirement = """
Enhancement + bug fix for the existing URL shortener.
(1) Links can optionally expire: the client may pass ttl_seconds (60 seconds to 365 days) when creating a
link. An expired link returns HTTP 410 Gone and is not counted as a click. The API returns expires_at.
(2) BUG: creating a link with a custom alias that already exists returns HTTP 500. It must return
409 Conflict with error code alias_conflict.
Existing clients and existing data must keep working (backward compatible, no downtime migration).
"""
    version = "1.1.0"
    features = ["Create short links (random 7-char base62 code or custom alias)", "302 redirect with click tracking",
                "Optional expiry: ttl_seconds (60 s - 365 d); expired links return 410",
                "Analytics: total, per day, top referrers, unique visitors (salted IP hash, no raw IPs)",
                "Delete links", "Health probe, request IDs, structured JSON access logs"]
    changes = ["Added optional link expiry (ttl_seconds, expires_at, HTTP 410)",
               "Fixed: duplicate custom alias returned 500, now 409 alias_conflict",
               "Refactor: repository raises DuplicateCodeError instead of leaking sqlite3.IntegrityError",
               "Schema migration 2 (additive column links.expires_at)"]
    tradeoffs = [
        "Expiry is checked on read (lazy) instead of a background purge job: simplest and always correct; "
        "expired rows stay until a later cleanup job (documented follow-up).",
        "Additive nullable column (no backfill) keeps the migration online and backward compatible; "
        "old rows simply never expire.",
        "Root-cause fix in the repository (domain error) rather than catching sqlite errors in the API: "
        "keeps the storage abstraction clean and fixes the random-code path too.",
    ]

    def requirements(self, payload, ctx):
        return {
            "title": "Link expiry + alias conflict fix",
            "summary": "Add optional TTL to links (410 after expiry, not counted) and fix the 500 on duplicate "
                       "alias by mapping the storage error to a 409 domain error.",
            "functional": [
                {"id": "FR-1", "text": "POST accepts optional integer ttl_seconds in [60, 31536000]; response has expires_at."},
                {"id": "FR-2", "text": "GET /{code} of an expired link returns 410 link_expired and records no click."},
                {"id": "FR-3", "text": "Duplicate custom alias returns 409 alias_conflict (was 500)."},
                {"id": "FR-4", "text": "Links without ttl_seconds behave exactly as before."},
            ],
            "nonfunctional": [
                {"id": "NFR-1", "text": "Online, additive schema migration; no downtime; existing rows valid."},
                {"id": "NFR-2", "text": "No storage-specific exceptions above the repository layer."},
            ],
            "acceptance": [
                {"id": "AC-1", "covers": ["FR-1"], "text": "ttl_seconds=120 -> 201 with expires_at = now+120s; ttl 5 -> 400."},
                {"id": "AC-2", "covers": ["FR-2"], "text": "After expiry GET -> 410, total_clicks unchanged."},
                {"id": "AC-3", "covers": ["FR-3"], "text": "Second POST with alias 'taken' -> 409 alias_conflict."},
                {"id": "AC-4", "covers": ["FR-4"], "text": "All existing v1 tests still pass unchanged."},
            ],
            "assumptions": [
                {"id": "A1", "key": "expiry_purge", "impact": "low", "question": "Delete expired rows?",
                 "default": "No: lazy check on read; purge job is a follow-up."},
                {"id": "A2", "key": "expired_stats", "impact": "low", "question": "Are stats of expired links visible?",
                 "default": "Yes: GET /stats still works for expired links (owners need history)."},
            ],
            "out_of_scope": ["Background purge job", "Changing TTL after creation"],
            "entities": ["insert_link", "IntegrityError", "create_link", "resolve", "alias", "migrations"],
            "security_sensitive": False,
            "data_changes": True,
        }

    def design(self, payload, ctx):
        return {
            "components": [
                {"name": "storage", "responsibility": "migration 2 + expires_at column; raise DuplicateCodeError",
                 "satisfies": ["FR-1", "FR-3"]},
                {"name": "service", "responsibility": "TTL validation, expiry check before click, 409 mapping",
                 "satisfies": ["FR-1", "FR-2", "FR-3", "FR-4"]},
                {"name": "api", "responsibility": "pass ttl_seconds; errors map automatically via http_status",
                 "satisfies": ["FR-1", "FR-2", "FR-3"]},
            ],
            "api_changes": ["POST /api/v1/links: optional ttl_seconds; Link.expires_at (nullable)",
                            "GET /{code}: new 410 response", "POST /api/v1/links: 409 now actually returned"],
            "data_changes": ["Migration 2: ALTER TABLE links ADD COLUMN expires_at TEXT (nullable, no backfill)"],
            "decisions": [
                {"title": "Root cause: storage leaks sqlite3.IntegrityError",
                 "rationale": "Service only caught IntegrityError on the random path; alias path let it bubble to "
                              "the API catch-all (500). Fix at the boundary: repository raises DuplicateCodeError.",
                 "alternatives": ["catch IntegrityError in API", "pre-check alias with SELECT (race condition)"]},
                {"title": "Lazy expiry check in service.resolve",
                 "rationale": "Correct without a scheduler; check happens before the click is recorded.",
                 "alternatives": ["background purge job", "DB trigger"]},
                {"title": "Additive nullable column",
                 "rationale": "Online migration, old binaries keep working (column ignored).",
                 "alternatives": ["new table link_expiry", "NOT NULL with default far future"]},
            ],
            "risks": [
                {"level": "high", "risk": "Schema migration on production data",
                 "mitigation": "Additive only, tested in unit tests (schema_version == 2), protected-path approval, "
                               "snapshot rollback."},
                {"level": "medium", "risk": "Clock skew between nodes for expiry",
                 "mitigation": "UTC everywhere; TTL minimum 60 s makes small skew irrelevant."},
                {"level": "low", "risk": "Clients rely on 500 for duplicates",
                 "mitigation": "409 was already documented in openapi.yaml; CHANGELOG entry."},
            ],
        }

    def planner(self, payload, ctx):
        return {"tasks": [
            {"id": "T1", "title": "Domain errors: LinkExpired (410), DuplicateCodeError", "files": ["shortener/errors.py"],
             "deps": [], "risk": "low", "covers": ["FR-2", "FR-3"], "kind": "code"},
            {"id": "T2", "title": "Model: expires_at + is_expired()", "files": ["shortener/models.py"], "deps": [],
             "risk": "low", "covers": ["FR-1"], "kind": "code"},
            {"id": "T3", "title": "Repository: migration 2, expires_at, map IntegrityError", "files": ["shortener/storage.py"],
             "deps": ["T1", "T2"], "risk": "medium", "covers": ["FR-1", "FR-3"], "kind": "code"},
            {"id": "T4", "title": "Service: TTL validation, expiry check, alias conflict", "files": ["shortener/service.py"],
             "deps": ["T3"], "risk": "medium", "covers": ["FR-1", "FR-2", "FR-3", "FR-4"], "kind": "code"},
            {"id": "T5", "title": "API: accept ttl_seconds", "files": ["shortener/api.py"], "deps": ["T4"],
             "risk": "low", "covers": ["FR-1"], "kind": "code"},
            {"id": "T6", "title": "Unit tests incl. bug regression", "files": ["tests/unit/test_expiry_and_conflicts.py"],
             "deps": ["T4"], "risk": "low", "covers": ["FR-1", "FR-2", "FR-3", "FR-4"], "kind": "test"},
            {"id": "T7", "title": "Integration tests 409/410", "files": ["tests/integration/test_expiry_conflict_api.py"],
             "deps": ["T5"], "risk": "low", "covers": ["FR-1", "FR-2", "FR-3"], "kind": "test"},
            {"id": "T8", "title": "OpenAPI: ttl_seconds, expires_at, 410", "files": ["openapi.yaml"], "deps": ["T5"],
             "risk": "low", "covers": [], "kind": "docs"},
        ]}

    def edits(self, ctx):
        return {
            "T1": [{"path": "shortener/errors.py", "op": "append", "content": '''

class LinkExpired(ShortenerError):
    http_status = 410
    error_code = "link_expired"


class DuplicateCodeError(Exception):
    """Raised by the repository when a code already exists (storage-agnostic)."""
'''}],
            "T2": [
                {"path": "shortener/models.py", "op": "replace", "find": "from datetime import datetime\n",
                 "content": "from datetime import datetime\nfrom typing import Optional\n"},
                {"path": "shortener/models.py", "op": "replace",
                 "find": "    click_count: int = 0\n\n    def to_dict(self, base_url: str) -> dict:\n",
                 "content": "    click_count: int = 0\n    expires_at: Optional[datetime] = None\n\n"
                            "    def is_expired(self, now: datetime) -> bool:\n"
                            "        return self.expires_at is not None and now >= self.expires_at\n\n"
                            "    def to_dict(self, base_url: str) -> dict:\n"},
                {"path": "shortener/models.py", "op": "replace",
                 "find": '            "click_count": self.click_count,\n',
                 "content": '            "click_count": self.click_count,\n'
                            '            "expires_at": self.expires_at.isoformat() if self.expires_at else None,\n'},
            ],
            "T3": [
                {"path": "shortener/storage.py", "op": "replace",
                 "find": '    CREATE INDEX idx_clicks_link_time ON clicks(link_id, clicked_at);\n    """,\n]',
                 "content": '    CREATE INDEX idx_clicks_link_time ON clicks(link_id, clicked_at);\n    """,\n'
                            '    # 2: optional link expiry (additive and nullable: online, backward compatible)\n'
                            '    """\n    ALTER TABLE links ADD COLUMN expires_at TEXT;\n    """,\n]'},
                {"path": "shortener/storage.py", "op": "replace", "find": "from .models import Link\n",
                 "content": "from .errors import DuplicateCodeError\nfrom .models import Link\n"},
                {"path": "shortener/storage.py", "op": "replace",
                 "find": '            click_count=row["click_count"],\n        )',
                 "content": '            click_count=row["click_count"],\n'
                            '            expires_at=_parse_ts(row["expires_at"]) if row["expires_at"] else None,\n        )'},
                {"path": "shortener/storage.py", "op": "replace",
                 "find": '''    def insert_link(self, code: str, target_url: str, created_at: datetime) -> Link:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO links (code, target_url, created_at) VALUES (?, ?, ?)",
                (code, target_url, created_at.isoformat()),
            )
            return Link(id=cur.lastrowid, code=code, target_url=target_url, created_at=created_at)
''',
                 "content": '''    def insert_link(self, code: str, target_url: str, created_at: datetime,
                    expires_at: Optional[datetime] = None) -> Link:
        try:
            with self._lock, self._conn:
                cur = self._conn.execute(
                    "INSERT INTO links (code, target_url, created_at, expires_at) VALUES (?, ?, ?, ?)",
                    (code, target_url, created_at.isoformat(), expires_at.isoformat() if expires_at else None),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateCodeError(code) from exc
        return Link(id=cur.lastrowid, code=code, target_url=target_url, created_at=created_at,
                    expires_at=expires_at)
'''},
            ],
            "T4": [
                {"path": "shortener/service.py", "op": "replace", "find": "import sqlite3\nfrom datetime import datetime, timezone\n",
                 "content": "from datetime import datetime, timedelta, timezone\n"},
                {"path": "shortener/service.py", "op": "replace",
                 "find": "from .errors import NotFound, ShortenerError, ValidationError\n",
                 "content": "from .errors import (AliasConflict, DuplicateCodeError, LinkExpired, NotFound, ShortenerError,\n"
                            "                     ValidationError)\n"},
                {"path": "shortener/service.py", "op": "replace", "find": "MAX_CODE_ATTEMPTS = 5\n",
                 "content": "MAX_CODE_ATTEMPTS = 5\nMIN_TTL_SECONDS = 60\nMAX_TTL_SECONDS = 365 * 24 * 3600\n"},
                {"path": "shortener/service.py", "op": "replace",
                 "find": '''    def create_link(self, target_url: object, custom_alias: Optional[str] = None) -> Link:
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
''',
                 "content": '''    def create_link(self, target_url: object, custom_alias: Optional[str] = None,
                    ttl_seconds: object = None) -> Link:
        url = validate_target_url(target_url, self.settings.max_url_length)
        now = self.clock()
        expires_at = self._expiry(now, ttl_seconds)
        if custom_alias is not None:
            if not isinstance(custom_alias, str) or not is_valid_alias(custom_alias):
                raise ValidationError("alias must be 3-32 chars of [A-Za-z0-9_-] and not reserved")
            try:
                return self.repo.insert_link(custom_alias, url, now, expires_at)
            except DuplicateCodeError:
                raise AliasConflict(f"alias '{custom_alias}' is already taken") from None
        for _ in range(MAX_CODE_ATTEMPTS):
            try:
                return self.repo.insert_link(generate_code(self.settings.code_length), url, now, expires_at)
            except DuplicateCodeError:
                continue  # random collision: try a new code
        raise ShortenerError("could not allocate a unique code")

    @staticmethod
    def _expiry(now: datetime, ttl_seconds: object) -> Optional[datetime]:
        if ttl_seconds is None:
            return None
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
            raise ValidationError("ttl_seconds must be an integer")
        if not MIN_TTL_SECONDS <= ttl_seconds <= MAX_TTL_SECONDS:
            raise ValidationError(f"ttl_seconds must be between {MIN_TTL_SECONDS} and {MAX_TTL_SECONDS}")
        return now + timedelta(seconds=ttl_seconds)
'''},
                {"path": "shortener/service.py", "op": "replace",
                 "find": "        link = self.get_link(code)\n        self.repo.record_click(",
                 "content": "        link = self.get_link(code)\n        if link.is_expired(self.clock()):\n"
                            "            raise LinkExpired(f\"link '{code}' has expired\")\n        self.repo.record_click("},
            ],
            "T5": [{"path": "shortener/api.py", "op": "replace",
                    "find": 'link = self.service.create_link(body.get("url"), body.get("alias"))',
                    "content": 'link = self.service.create_link(body.get("url"), body.get("alias"), body.get("ttl_seconds"))'}],
            "T6": [{"path": "tests/unit/test_expiry_and_conflicts.py", "op": "create", "content": UNIT_TESTS}],
            "T7": [{"path": "tests/integration/test_expiry_conflict_api.py", "op": "create", "content": INTEGRATION_TESTS}],
            "T8": [
                {"path": "openapi.yaml", "op": "replace", "find": "  version: 1.0.0\n", "content": "  version: 1.1.0\n"},
                {"path": "openapi.yaml", "op": "replace",
                 "find": '        "302": {description: Redirect}\n        "404": {description: Not found}\ncomponents:',
                 "content": '        "302": {description: Redirect}\n        "404": {description: Not found}\n'
                            '        "410": {description: Link expired}\ncomponents:'},
                {"path": "openapi.yaml", "op": "replace",
                 "find": '        alias: {type: string, pattern: "^[A-Za-z0-9_-]{3,32}$"}\n',
                 "content": '        alias: {type: string, pattern: "^[A-Za-z0-9_-]{3,32}$"}\n'
                            '        ttl_seconds: {type: integer, minimum: 60, maximum: 31536000}\n'},
                {"path": "openapi.yaml", "op": "replace",
                 "find": "        click_count: {type: integer}\n",
                 "content": "        click_count: {type: integer}\n        expires_at: {type: string, format: date-time, nullable: true}\n"},
            ],
        }
