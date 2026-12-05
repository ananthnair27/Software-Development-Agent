# Changelog

## 1.2.0 - Safer and faster short links
- Reject unsafe target URLs (SSRF / phishing patterns) with 400 unsafe_url
- Per-client token-bucket rate limiting on POST /api/v1/links (429 + Retry-After)

## 1.1.0 - Link expiry + alias conflict fix
- Added optional link expiry (ttl_seconds, expires_at, HTTP 410)
- Fixed: duplicate custom alias returned 500, now 409 alias_conflict
- Refactor: repository raises DuplicateCodeError instead of leaking sqlite3.IntegrityError
- Schema migration 2 (additive column links.expires_at)

## 1.0.0 - URL shortener service v1
- Initial service: create/get/delete links, redirect, analytics, health
- OpenAPI 3 contract, unit + integration tests

