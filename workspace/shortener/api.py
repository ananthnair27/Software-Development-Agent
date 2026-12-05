"""HTTP layer: routing, JSON (de)serialisation, error mapping, request logging."""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from typing import Callable, Optional

from .config import Settings
from .errors import RateLimited, ShortenerError, ValidationError
from .ratelimit import TokenBucketLimiter
from .service import LinkService

log = logging.getLogger("shortener.api")

CODE = r"(?P<code>[A-Za-z0-9_-]{3,32})"

# (method, path regex, handler method name). Single source of truth for routing.
ROUTES: list[tuple[str, re.Pattern, str]] = [
    ("GET", re.compile(r"^/healthz$"), "health"),
    ("POST", re.compile(r"^/api/v1/links$"), "create_link"),
    ("GET", re.compile(rf"^/api/v1/links/{CODE}$"), "get_link"),
    ("GET", re.compile(rf"^/api/v1/links/{CODE}/stats$"), "get_stats"),
    ("DELETE", re.compile(rf"^/api/v1/links/{CODE}$"), "delete_link"),
    ("GET", re.compile(rf"^/{CODE}$"), "redirect"),
]


class ApiResponse:
    def __init__(self, status: int, body: Optional[dict] = None, headers: Optional[dict] = None) -> None:
        self.status = status
        self.body = body
        self.headers = headers or {}


class Api:
    """Framework-free controller; each handler returns an ApiResponse."""

    def __init__(self, service: LinkService, settings: Settings) -> None:
        self.service = service
        self.settings = settings
        self.create_limiter = TokenBucketLimiter(settings.rate_limit_per_minute, per_seconds=60)

    def health(self, req: "Request") -> ApiResponse:
        return ApiResponse(200, {"status": "ok"})

    def create_link(self, req: "Request") -> ApiResponse:
        allowed, retry_after = self.create_limiter.allow(req.client_ip)
        if not allowed:
            raise RateLimited(retry_after)
        body = req.json()
        link = self.service.create_link(body.get("url"), body.get("alias"), body.get("ttl_seconds"))
        return ApiResponse(201, link.to_dict(self.settings.base_url),
                           {"Location": f"/api/v1/links/{link.code}"})

    def get_link(self, req: "Request") -> ApiResponse:
        return ApiResponse(200, self.service.get_link(req.params["code"]).to_dict(self.settings.base_url))

    def get_stats(self, req: "Request") -> ApiResponse:
        return ApiResponse(200, self.service.get_stats(req.params["code"]))

    def delete_link(self, req: "Request") -> ApiResponse:
        self.service.delete_link(req.params["code"])
        return ApiResponse(204)

    def redirect(self, req: "Request") -> ApiResponse:
        target = self.service.resolve(req.params["code"], req.headers.get("Referer"),
                                      req.headers.get("User-Agent"), req.client_ip)
        return ApiResponse(302, None, {"Location": target, "Cache-Control": "no-store"})


class Request:
    def __init__(self, method: str, path: str, headers, body: bytes, client_ip: str, params: dict) -> None:
        self.method, self.path, self.headers = method, path, headers
        self.body, self.client_ip, self.params = body, client_ip, params

    def json(self) -> dict:
        if not self.body:
            raise ValidationError("request body must be a JSON object")
        try:
            data = json.loads(self.body)
        except (ValueError, UnicodeDecodeError):
            raise ValidationError("request body is not valid JSON") from None
        if not isinstance(data, dict):
            raise ValidationError("request body must be a JSON object")
        return data


def make_handler(api: Api) -> Callable[..., BaseHTTPRequestHandler]:
    settings = api.settings

    class Handler(BaseHTTPRequestHandler):
        server_version = "shortener/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # silence default stderr logging
            pass

        def _dispatch(self, method: str) -> None:
            started = time.perf_counter()
            request_id = self.headers.get("X-Request-ID") or uuid.uuid4().hex
            path = self.path.split("?", 1)[0]
            try:
                resp = self._route(method, path)
            except ShortenerError as exc:
                resp = ApiResponse(exc.http_status, {"error": {"code": exc.error_code, "message": exc.message}},
                                   getattr(exc, "headers", None))
            except Exception:  # noqa: BLE001 - last-resort guard, never leak internals
                log.exception("unhandled error request_id=%s", request_id)
                resp = ApiResponse(500, {"error": {"code": "internal_error", "message": "internal error"}})
            self._send(resp, request_id)
            log.info(json.dumps({"request_id": request_id, "method": method, "path": path,
                                 "status": resp.status,
                                 "ms": round((time.perf_counter() - started) * 1000, 2)}))

        def _route(self, method: str, path: str) -> ApiResponse:
            path_matched = False
            for route_method, pattern, name in ROUTES:
                match = pattern.match(path)
                if not match:
                    continue
                path_matched = True
                if route_method != method:
                    continue
                length = int(self.headers.get("Content-Length") or 0)
                if length > settings.max_body_bytes:
                    return ApiResponse(413, {"error": {"code": "payload_too_large", "message": "body too large"}})
                body = self.rfile.read(length) if length else b""
                req = Request(method, path, self.headers, body, self.client_address[0], match.groupdict())
                return getattr(api, name)(req)
            if path_matched:
                return ApiResponse(405, {"error": {"code": "method_not_allowed", "message": method}})
            return ApiResponse(404, {"error": {"code": "not_found", "message": "route not found"}})

        def _send(self, resp: ApiResponse, request_id: str) -> None:
            payload = b"" if resp.body is None else json.dumps(resp.body).encode()
            self.send_response(resp.status)
            self.send_header("X-Request-ID", request_id)
            self.send_header("X-Content-Type-Options", "nosniff")
            for key, value in resp.headers.items():
                self.send_header(key, value)
            if payload:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload and resp.status != HTTPStatus.NO_CONTENT:
                self.wfile.write(payload)

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_DELETE(self):
            self._dispatch("DELETE")

    return Handler
