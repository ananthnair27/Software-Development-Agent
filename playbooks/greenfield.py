"""Scenario 1 - Greenfield: build the URL shortener from an empty workspace."""

from .base import BasePlaybook, template

FILES = {
    "T1": ["shortener/__init__.py", "shortener/config.py", "shortener/errors.py", "shortener/models.py"],
    "T2": ["shortener/codes.py", "shortener/validation.py"],
    "T3": ["shortener/storage.py"],
    "T4": ["shortener/service.py"],
    "T5": ["shortener/api.py", "shortener/server.py"],
    "T6": ["tests/__init__.py", "tests/unit/__init__.py", "tests/unit/test_codes_validation.py",
           "tests/unit/test_service.py"],
    "T7": ["tests/integration/__init__.py", "tests/integration/helpers.py", "tests/integration/test_api.py"],
    "T8": ["openapi.yaml"],
}


class Playbook(BasePlaybook):
    requirement = """
Build a URL shortener service. Users can create a short link for a long URL (optionally with a custom
alias), are redirected when they open the short link, can see click analytics (total clicks, clicks per
day, top referrers, unique visitors) and can delete a link. Provide a health endpoint. Raw visitor IP
addresses must not be stored. Redirect p95 latency must stay under 50 ms on a single node; codes are
7 characters.
"""
    version = "1.0.0"
    features = ["Create short links (random 7-char base62 code or custom alias)", "302 redirect with click tracking",
                "Analytics: total, per day, top referrers, unique visitors (salted IP hash, no raw IPs)",
                "Delete links", "Health probe, request IDs, structured JSON access logs"]
    changes = ["Initial service: create/get/delete links, redirect, analytics, health",
               "OpenAPI 3 contract, unit + integration tests"]
    tradeoffs = [
        "Standard library only (no FastAPI/Flask): zero supply-chain surface and runs anywhere, at the cost of "
        "hand-written routing.",
        "302 (not 301) redirects so browsers do not cache them and every click is counted.",
        "Random codes + unique index + bounded retry instead of a global counter: no coordination between "
        "nodes and codes are not guessable; collision chance is negligible at 62^7.",
    ]

    def requirements(self, payload, ctx):
        return {
            "title": "URL shortener service v1",
            "summary": "A small HTTP service that maps short codes to long URLs, redirects, and reports "
                       "privacy-preserving click analytics.",
            "functional": [
                {"id": "FR-1", "text": "POST /api/v1/links creates a short link for an http(s) URL."},
                {"id": "FR-2", "text": "Optional custom alias (3-32 chars [A-Za-z0-9_-], reserved words blocked)."},
                {"id": "FR-3", "text": "GET /{code} redirects (302) to the target and records a click."},
                {"id": "FR-4", "text": "GET /api/v1/links/{code}/stats returns total, per-day, top referrers, "
                                       "unique visitors."},
                {"id": "FR-5", "text": "DELETE /api/v1/links/{code} removes a link."},
                {"id": "FR-6", "text": "GET /healthz returns 200 when the service is up."},
            ],
            "nonfunctional": [
                {"id": "NFR-1", "text": "Redirect p95 < 50 ms on one node (indexed lookup, no external calls)."},
                {"id": "NFR-2", "text": "Privacy: never persist raw client IPs (salted SHA-256 hash only)."},
                {"id": "NFR-3", "text": "Security: strict input validation; only http/https targets; body size limit."},
                {"id": "NFR-4", "text": "Operability: request IDs, structured logs, consistent JSON errors."},
                {"id": "NFR-5", "text": "No third-party runtime dependencies."},
            ],
            "acceptance": [
                {"id": "AC-1", "covers": ["FR-1"], "text": "Valid URL -> 201 with code and short_url; invalid -> 400."},
                {"id": "AC-2", "covers": ["FR-2"], "text": "Alias 'promo' is used as the code; alias 'api' -> 400."},
                {"id": "AC-3", "covers": ["FR-3"], "text": "GET /{code} -> 302 Location=target; unknown -> 404."},
                {"id": "AC-4", "covers": ["FR-4"], "text": "After N clicks stats show N, grouped by day and referrer."},
                {"id": "AC-5", "covers": ["FR-5"], "text": "DELETE -> 204, then redirect -> 404."},
                {"id": "AC-6", "covers": ["FR-6"], "text": "/healthz -> 200 {status: ok}."},
            ],
            "assumptions": [
                {"id": "A1", "key": "auth", "impact": "medium", "question": "Is authentication required?",
                 "default": "Not in v1; service runs behind an API gateway that authenticates callers."},
                {"id": "A2", "key": "storage", "impact": "low", "question": "Which datastore?",
                 "default": "SQLite behind a repository interface (swap for Azure SQL/Postgres later)."},
            ],
            "out_of_scope": ["User accounts and UI", "Custom domains", "Bulk import"],
            "entities": ["link", "code", "alias", "click", "redirect", "stats"],
            "security_sensitive": False,
            "data_changes": True,
        }

    def design(self, payload, ctx):
        return {
            "components": [
                {"name": "api (HTTP layer)", "responsibility": "routing, JSON, error mapping, request ids",
                 "satisfies": ["FR-1", "FR-3", "FR-4", "FR-5", "FR-6"]},
                {"name": "service", "responsibility": "business rules: validation, codes, aliases, click recording",
                 "satisfies": ["FR-1", "FR-2", "FR-3", "FR-4", "FR-5"]},
                {"name": "storage (repository)", "responsibility": "SQLite schema, versioned migrations, queries",
                 "satisfies": ["FR-1", "FR-4", "FR-5"]},
                {"name": "codes + validation", "responsibility": "base62 codes, alias rules, URL validation",
                 "satisfies": ["FR-1", "FR-2"]},
            ],
            "api_changes": ["New REST API v1 (see openapi.yaml)"],
            "data_changes": ["links(code UNIQUE, target_url, created_at, click_count)",
                             "clicks(link_id, clicked_at, referrer, user_agent, ip_hash) + index (link_id, clicked_at)"],
            "decisions": [
                {"title": "Layered design: api -> service -> repository",
                 "rationale": "Business rules are testable without HTTP or SQL; storage can be swapped.",
                 "alternatives": ["single module", "framework (FastAPI)"]},
                {"title": "Random base62 codes with unique index and bounded retry",
                 "rationale": "No central counter, not enumerable, 3.5e12 space.",
                 "alternatives": ["auto-increment + base62", "hash of URL"]},
                {"title": "302 redirect + Cache-Control: no-store",
                 "rationale": "Every click reaches the service so analytics are accurate.",
                 "alternatives": ["301 permanent redirect"]},
                {"title": "Hash visitor IPs with a salt",
                 "rationale": "Unique-visitor counts without storing personal data.",
                 "alternatives": ["store raw IP", "no unique counting"]},
            ],
            "risks": [
                {"level": "medium", "risk": "SQLite write lock limits throughput",
                 "mitigation": "WAL mode; repository interface allows Postgres; clicks could go to a queue."},
                {"level": "medium", "risk": "Open redirect abuse (phishing links)",
                 "mitigation": "Scheme allow-list now; URL reputation / rate limiting in a later iteration."},
                {"level": "low", "risk": "Code collision", "mitigation": "UNIQUE index + retry (max 5)."},
            ],
        }

    def planner(self, payload, ctx):
        return {"tasks": [
            {"id": "T1", "title": "Scaffold package: config, errors, models", "files": FILES["T1"], "deps": [],
             "risk": "low", "covers": ["FR-6"], "kind": "code"},
            {"id": "T2", "title": "Short codes, alias rules, URL validation", "files": FILES["T2"], "deps": ["T1"],
             "risk": "low", "covers": ["FR-1", "FR-2"], "kind": "code"},
            {"id": "T3", "title": "SQLite repository + migrations + analytics queries", "files": FILES["T3"],
             "deps": ["T1"], "risk": "medium", "covers": ["FR-4", "FR-5"], "kind": "code"},
            {"id": "T4", "title": "LinkService business logic", "files": FILES["T4"], "deps": ["T2", "T3"],
             "risk": "low", "covers": ["FR-1", "FR-2", "FR-3", "FR-4", "FR-5"], "kind": "code"},
            {"id": "T5", "title": "HTTP API + server entry point", "files": FILES["T5"], "deps": ["T4"],
             "risk": "medium", "covers": ["FR-1", "FR-3", "FR-6"], "kind": "code"},
            {"id": "T6", "title": "Unit tests", "files": FILES["T6"], "deps": ["T4"], "risk": "low",
             "covers": ["FR-1", "FR-2", "FR-4", "FR-5"], "kind": "test"},
            {"id": "T7", "title": "Integration tests (live HTTP server)", "files": FILES["T7"], "deps": ["T5"],
             "risk": "low", "covers": ["FR-3", "FR-6"], "kind": "test"},
            {"id": "T8", "title": "OpenAPI contract", "files": FILES["T8"], "deps": ["T5"], "risk": "low",
             "covers": [], "kind": "docs"},
        ]}

    def edits(self, ctx):
        return {tid: [{"path": f, "op": "create", "content": template(f)} for f in files]
                for tid, files in FILES.items()}
