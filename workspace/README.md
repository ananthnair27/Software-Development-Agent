# URL Shortener (v1.2.0)

Small, dependency-free URL shortener (Python 3.10+ standard library only).
Generated and maintained by the agentic SDLC orchestrator; reviewed by a human.

## Features
- Create short links (random code or custom alias), optional expiry (ttl_seconds)
- Unsafe target protection: internal/loopback/link-local IPs, internal host names, credentials in URL
- Per-client rate limiting on link creation (429 + Retry-After)
- 302 redirect with click tracking; analytics without raw IPs
- Health probe, request IDs, JSON logs

## Run
```bash
python -m shortener.server            # http://127.0.0.1:8080
SHORTENER_PORT=9000 SHORTENER_DB=/tmp/links.db python -m shortener.server
```

## Try it
```bash
curl -s -X POST localhost:8080/api/v1/links -H 'Content-Type: application/json' \
     -d '{"url": "https://example.com/very/long/path", "alias": "demo"}'
curl -i localhost:8080/demo                     # 302 -> target
curl -s localhost:8080/api/v1/links/demo/stats  # analytics
```

## Test
```bash
python -m unittest discover -s tests -t .
```

## API
See `openapi.yaml` (kept in sync with the code by the docs gate).

## Configuration
| Variable | Default | Meaning |
|---|---|---|
| SHORTENER_HOST / SHORTENER_PORT | 127.0.0.1 / 8080 | bind address |
| SHORTENER_DB | shortener.db | SQLite file |
| SHORTENER_BASE_URL | http://host:port | prefix for short_url |
| SHORTENER_IP_SALT | change-me | salt for hashed visitor IPs (set a secret in prod) |
