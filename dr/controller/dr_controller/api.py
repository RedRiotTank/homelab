"""Small authenticated HTTP API and Prometheus endpoint."""

from __future__ import annotations

import hmac
import json
import logging
import re
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .config import Config
from .metrics import render_metrics
from .service import (
    AuthorizationError,
    ConflictError,
    DrError,
    DrService,
    NotFoundError,
    ValidationError,
)


DRILL_ROUTE = re.compile(
    r"^/api/v1/drills/([^/]+)(?:/(approve|cancel|complete|cutover|router|"
    r"check|pass|fail|abort|recover|rollback|shadow))?$"
)
EXECUTOR_JOB_ROUTE = re.compile(r"^/api/v1/executor/jobs/([^/]+)(?:/(event|finish))?$")
MAX_BODY_BYTES = 64 * 1024


def _clip(value: object, limit: int) -> str:
    text = "" if value is None else str(value)
    if len(text) <= limit:
        return text
    return text[:limit] + f"... [truncated {len(text) - limit} chars]"


def _make_handler(service: DrService, config: Config, logger: logging.Logger):
    class Handler(BaseHTTPRequestHandler):
        server_version = "dr-controller/0.1"
        sys_version = ""

        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug("api %s - %s", self.address_string(), fmt % args)

        # ------------------------------------------------------------------
        # Helpers
        # ------------------------------------------------------------------
        def _json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _text(self, status: int, body: str, content_type: str) -> None:
            encoded = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _body(self) -> dict[str, Any]:
            raw_length = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_length)
            except ValueError as exc:
                raise ValidationError("invalid Content-Length") from exc
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValidationError("request body is too large")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValidationError("request body must be valid JSON") from exc
            if not isinstance(payload, dict):
                raise ValidationError("request body must be a JSON object")
            return payload

        def _authorized(self) -> bool:
            if config.api_token:
                header = self.headers.get("Authorization", "")
                expected = f"Bearer {config.api_token}"
                return hmac.compare_digest(header, expected)
            # No token configured: only allow loopback, never the LAN/tailnet.
            return self.client_address[0] in ("127.0.0.1", "::1")

        def _require_auth(self) -> bool:
            if self._authorized():
                return True
            self._json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "unauthorized", "detail": "Bearer token required"},
            )
            return False

        def _handle_error(self, exc: Exception) -> None:
            if isinstance(exc, ValidationError):
                self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "validation", "detail": str(exc)})
            elif isinstance(exc, AuthorizationError):
                self._json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "detail": str(exc)})
            elif isinstance(exc, NotFoundError):
                self._json(HTTPStatus.NOT_FOUND, {"error": "not_found", "detail": str(exc)})
            elif isinstance(exc, ConflictError):
                self._json(HTTPStatus.CONFLICT, {"error": "conflict", "detail": str(exc)})
            elif isinstance(exc, DrError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "dr_error", "detail": str(exc)})
            elif isinstance(exc, (TypeError, ValueError)):
                self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "validation", "detail": str(exc)})
            else:
                logger.exception("unexpected API error")
                self._json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "internal", "detail": "unexpected error"},
                )

        # ------------------------------------------------------------------
        # GET
        # ------------------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/healthz":
                self._json(HTTPStatus.OK, {"ok": True, "service": "dr-controller"})
                return
            if path == "/metrics":
                self._text(
                    HTTPStatus.OK,
                    render_metrics(service.status()),
                    "text/plain; version=0.0.4; charset=utf-8",
                )
                return
            if not self._require_auth():
                return
            try:
                if path == "/api/v1/status":
                    self._json(HTTPStatus.OK, service.status())
                    return
                if path == "/api/v1/drills":
                    self._json(HTTPStatus.OK, {"drills": service.list_drills()})
                    return
                match = DRILL_ROUTE.match(path)
                if match and match.group(2) is None:
                    drill = service.get_drill(match.group(1))
                    events = service.get_drill_events(match.group(1), limit=30)
                    jobs = service.db.list_jobs(drill["id"], limit=20)
                    # Keep the logs endpoint bounded: failed jobs can carry a
                    # full traceback and event payloads can be large. The bot
                    # only renders the last few entries.
                    for event in events:
                        event["message"] = _clip(event.get("message"), 1000)
                        event["data"] = _clip(event.get("data"), 1000)
                    for job in jobs:
                        job["error"] = _clip(job.get("error"), 2000)
                        job["payload"] = _clip(job.get("payload"), 1000)
                        job["result"] = _clip(job.get("result"), 2000)
                    drill["reason"] = _clip(drill.get("reason"), 1000)
                    self._json(
                        HTTPStatus.OK,
                        {
                            "drill": drill,
                            "events": events,
                            "checks": service.db.list_checks(drill["id"]),
                            "jobs": jobs,
                        },
                    )
                    return
                self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            except Exception as exc:  # pragma: no cover - defensive boundary
                self._handle_error(exc)

        # ------------------------------------------------------------------
        # POST
        # ------------------------------------------------------------------
        def do_POST(self) -> None:  # noqa: N802
            if not self._require_auth():
                return
            path = urlparse(self.path).path
            try:
                body = self._body()
                if path == "/api/v1/drills":
                    drill = service.create_plan(
                        node=str(body.get("node", "")),
                        profile=body.get("profile"),
                        target=body.get("target"),
                        requested_by=body.get("requested_by"),
                    )
                    self._json(HTTPStatus.CREATED, {"drill": drill})
                    return
                if path == "/api/v1/snooze":
                    result = service.snooze(
                        user_id=body.get("user_id"),
                        days=body.get("days"),
                    )
                    self._json(HTTPStatus.OK, result)
                    return
                if path == "/api/v1/executor/claim":
                    job = service.claim_executor_job(
                        str(body.get("executor_id", "")),
                    )
                    if job is None:
                        self._json(HTTPStatus.OK, {"job": None})
                    else:
                        self._json(HTTPStatus.OK, {"job": job})
                    return
                if path == "/api/v1/executor/heartbeat":
                    self._json(
                        HTTPStatus.OK,
                        service.executor_heartbeat(str(body.get("executor_id", ""))),
                    )
                    return
                executor_match = EXECUTOR_JOB_ROUTE.match(path)
                if executor_match:
                    job_id, action = executor_match.group(1), executor_match.group(2)
                    if action == "event":
                        service.executor_job_event(
                            job_id,
                            executor_id=str(body.get("executor_id", "")),
                            message=str(body.get("message", "")),
                        )
                        self._json(HTTPStatus.OK, {"ok": True})
                        return
                    if action == "finish":
                        drill = service.finish_job(
                            job_id,
                            executor_id=str(body.get("executor_id", "")),
                            status=str(body.get("status", "")),
                            result=body.get("result") or {},
                            error=str(body.get("error", "")),
                        )
                        self._json(HTTPStatus.OK, {"drill": drill})
                        return
                match = DRILL_ROUTE.match(path)
                if match:
                    drill_id, action = match.group(1), match.group(2)
                    if action == "approve":
                        drill = service.approve(
                            drill_id,
                            user_id=body.get("user_id"),
                            confirm=str(body.get("confirm", "")),
                        )
                        self._json(HTTPStatus.OK, {"drill": drill})
                        return
                    if action == "cutover":
                        drill = service.start_cutover(
                            drill_id,
                            user_id=body.get("user_id"),
                            confirm=str(body.get("confirm", "")),
                        )
                        self._json(HTTPStatus.OK, {"drill": drill})
                        return
                    if action == "shadow":
                        drill = service.start_shadow(
                            drill_id,
                            user_id=body.get("user_id"),
                            confirm=str(body.get("confirm", "")),
                        )
                        self._json(HTTPStatus.OK, {"drill": drill})
                        return
                    if action == "router":
                        drill = service.router_confirm(
                            drill_id,
                            user_id=body.get("user_id"),
                            direction=str(body.get("direction", "")),
                        )
                        self._json(HTTPStatus.OK, {"drill": drill})
                        return
                    if action == "check":
                        check = service.record_check(
                            drill_id,
                            user_id=body.get("user_id"),
                            service=str(body.get("service", "")),
                            result=str(body.get("result", "")),
                            note=str(body.get("note", "")),
                        )
                        self._json(HTTPStatus.OK, {"check": check})
                        return
                    if action == "pass":
                        drill = service.pass_validation(
                            drill_id,
                            user_id=body.get("user_id"),
                            confirm=str(body.get("confirm", "")),
                        )
                        self._json(HTTPStatus.OK, {"drill": drill})
                        return
                    if action == "fail":
                        drill = service.fail_validation(
                            drill_id,
                            user_id=body.get("user_id"),
                            reason=str(body.get("reason", "")),
                        )
                        self._json(HTTPStatus.OK, {"drill": drill})
                        return
                    if action == "abort":
                        drill = service.abort(
                            drill_id,
                            user_id=body.get("user_id"),
                            reason=str(body.get("reason", "")),
                        )
                        self._json(HTTPStatus.OK, {"drill": drill})
                        return
                    if action == "rollback":
                        drill = service.abort(
                            drill_id,
                            user_id=body.get("user_id"),
                            reason=str(body.get("reason", "rollback requested")),
                        )
                        self._json(HTTPStatus.OK, {"drill": drill})
                        return
                    if action == "recover":
                        drill = service.recover(
                            drill_id,
                            user_id=body.get("user_id"),
                            confirm=str(body.get("confirm", "")),
                            reason=str(body.get("reason", "")),
                        )
                        self._json(HTTPStatus.OK, {"drill": drill})
                        return
                    if action == "cancel":
                        drill = service.cancel(
                            drill_id,
                            user_id=body.get("user_id"),
                            reason=str(body.get("reason", "")),
                        )
                        self._json(HTTPStatus.OK, {"drill": drill})
                        return
                    if action == "complete":
                        drill = service.complete(
                            drill_id,
                            user_id=body.get("user_id"),
                            confirm=str(body.get("confirm", "")),
                            result=str(body.get("result", "")),
                        )
                        self._json(HTTPStatus.OK, {"drill": drill})
                        return
                self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            except Exception as exc:
                self._handle_error(exc)

    return Handler


class ApiServer:
    def __init__(
        self,
        service: DrService,
        config: Config,
        logger: logging.Logger | None = None,
        host: str | None = None,
        port: int | None = None,
    ):
        self.logger = logger or logging.getLogger(__name__)
        self._httpd = ThreadingHTTPServer(
            (host or config.api_host, config.api_port if port is None else port),
            _make_handler(service, config, self.logger),
        )
        self._httpd.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="dr-api",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread:
            self._thread.join(timeout=5)
