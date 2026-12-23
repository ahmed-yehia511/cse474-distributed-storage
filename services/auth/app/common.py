"""Shared microservice conventions for CSE474 Distributed File Storage.

Canonical source: templates/service_common.py
Each service keeps its own copy at services/<name>/app/common.py so every
service remains 100% independently buildable (no cross-directory imports).
Run `python scripts/sync_common.py` after updating this template.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

ReadinessCheck = Callable[[], tuple[bool, str] | Awaitable[tuple[bool, str]]]
MetricProvider = Callable[[], list[str]]


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line structured JSON for stdout."""

    def __init__(self, service_name: str) -> None:
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "service": self.service_name,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in (
            "request_id",
            "method",
            "path",
            "status_code",
            "duration_ms",
            "event",
            "details",
        ):
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(service_name: str, level: str = "INFO") -> logging.Logger:
    """Configure root/service logger to emit structured JSON logs to stdout."""
    logger = logging.getLogger(service_name)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonLogFormatter(service_name))
        logger.addHandler(handler)
    return logger


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    parts = [f'{k}="{_escape_label(str(v))}"' for k, v in sorted(labels.items())]
    return "{" + ",".join(parts) + "}"


class MetricsRegistry:
    """Minimal thread-safe Prometheus exposition registry (no external deps)."""

    def __init__(self, service_name: str) -> None:
        self.service_name = service_name
        self._lock = threading.Lock()
        self._requests_total: dict[tuple[str, str, str], int] = {}
        self._errors_total: dict[tuple[str, str, str], int] = {}
        self._hist_buckets: dict[tuple[str, str], list[int]] = {}
        self._hist_sum: dict[tuple[str, str], float] = {}
        self._hist_count: dict[tuple[str, str], int] = {}
        self._custom_providers: list[MetricProvider] = []

    def add_provider(self, provider: MetricProvider) -> None:
        with self._lock:
            self._custom_providers.append(provider)

    def observe_request(self, method: str, path: str, status_code: int, duration_s: float) -> None:
        status = str(status_code)
        req_key = (method, path, status)
        hist_key = (method, path)
        with self._lock:
            self._requests_total[req_key] = self._requests_total.get(req_key, 0) + 1
            if status_code >= 400:
                self._errors_total[req_key] = self._errors_total.get(req_key, 0) + 1
            if hist_key not in self._hist_buckets:
                self._hist_buckets[hist_key] = [0] * len(DEFAULT_BUCKETS)
                self._hist_sum[hist_key] = 0.0
                self._hist_count[hist_key] = 0
            buckets = self._hist_buckets[hist_key]
            for idx, bound in enumerate(DEFAULT_BUCKETS):
                if duration_s <= bound:
                    buckets[idx] += 1
            self._hist_sum[hist_key] += duration_s
            self._hist_count[hist_key] += 1

    def render(self) -> str:
        lines: list[str] = [
            "# HELP http_requests_total Total number of HTTP requests.",
            "# TYPE http_requests_total counter",
        ]
        with self._lock:
            for (method, path, status), value in sorted(self._requests_total.items()):
                labels = _format_labels(
                    {
                        "service": self.service_name,
                        "method": method,
                        "path": path,
                        "status": status,
                    }
                )
                lines.append(f"http_requests_total{labels} {value}")

            lines.append("# HELP http_errors_total Total number of HTTP 4xx/5xx responses.")
            lines.append("# TYPE http_errors_total counter")
            for (method, path, status), value in sorted(self._errors_total.items()):
                labels = _format_labels(
                    {
                        "service": self.service_name,
                        "method": method,
                        "path": path,
                        "status": status,
                    }
                )
                lines.append(f"http_errors_total{labels} {value}")

            lines.append("# HELP http_request_duration_seconds HTTP request latency in seconds.")
            lines.append("# TYPE http_request_duration_seconds histogram")
            for (method, path), buckets in sorted(self._hist_buckets.items()):
                for bound, count in zip(DEFAULT_BUCKETS, buckets, strict=True):
                    labels = _format_labels(
                        {
                            "service": self.service_name,
                            "method": method,
                            "path": path,
                            "le": str(bound),
                        }
                    )
                    lines.append(f"http_request_duration_seconds_bucket{labels} {count}")
                inf_labels = _format_labels(
                    {"service": self.service_name, "method": method, "path": path, "le": "+Inf"}
                )
                lines.append(
                    f"http_request_duration_seconds_bucket{inf_labels} "
                    f"{self._hist_count[(method, path)]}"
                )
                base_labels = _format_labels(
                    {"service": self.service_name, "method": method, "path": path}
                )
                lines.append(
                    f"http_request_duration_seconds_sum{base_labels} "
                    f"{self._hist_sum[(method, path)]:.6f}"
                )
                lines.append(
                    f"http_request_duration_seconds_count{base_labels} "
                    f"{self._hist_count[(method, path)]}"
                )

            providers = list(self._custom_providers)

        for provider in providers:
            lines.extend(provider())

        return "\n".join(lines) + "\n"


def get_request_id(request: Request) -> str:
    rid = getattr(request.state, "request_id", None)
    if isinstance(rid, str) and rid:
        return rid
    return str(uuid.uuid4())


def success_response(
    service_name: str,
    data: Any,
    request_id: str,
    status_code: int = 200,
) -> JSONResponse:
    """Return the exact Section 3 success JSON envelope."""
    return JSONResponse(
        status_code=status_code,
        content={
            "success": True,
            "data": data,
            "meta": {
                "service": service_name,
                "request_id": request_id,
            },
        },
        headers={"X-Request-ID": request_id},
    )


def error_response(
    service_name: str,
    code: str,
    message: str,
    request_id: str,
    status_code: int = 400,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    """Return the exact Section 3 error JSON envelope."""
    return JSONResponse(
        status_code=status_code,
        content={
            "success": False,
            "error": {
                "code": code,
                "message": message,
                "details": details if details is not None else {},
            },
            "meta": {
                "service": service_name,
                "request_id": request_id,
            },
        },
        headers={"X-Request-ID": request_id},
    )


class AppError(Exception):
    """Domain error mapped directly to the standard JSON error envelope."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


def _route_label(request: Request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else "__unmatched__"


def _http_code_name(status_code: int) -> str:
    mapping = {
        400: "BAD_REQUEST",
        401: "UNAUTHORIZED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        405: "METHOD_NOT_ALLOWED",
        409: "CONFLICT",
        422: "VALIDATION_ERROR",
        429: "TOO_MANY_REQUESTS",
        500: "INTERNAL_ERROR",
        502: "BAD_GATEWAY",
        503: "SERVICE_UNAVAILABLE",
        504: "GATEWAY_TIMEOUT",
    }
    return mapping.get(status_code, f"HTTP_{status_code}")


def create_service_app(
    service_name: str,
    version: str = "0.1.0",
    log_level: str = "INFO",
    readiness_checks: dict[str, ReadinessCheck] | None = None,
) -> FastAPI:
    """Create a FastAPI app pre-wired with spec envelope, request_id, logs, and probes."""
    logger = configure_logging(service_name, log_level)
    metrics = MetricsRegistry(service_name)
    checks: dict[str, ReadinessCheck] = dict(readiness_checks or {})

    app = FastAPI(title=f"CSE474 {service_name}", version=version)
    app.state.service_name = service_name
    app.state.logger = logger
    app.state.metrics = metrics
    app.state.readiness_checks = checks

    @app.middleware("http")
    async def request_context_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        incoming_id = request.headers.get("X-Request-ID")
        request_id = incoming_id.strip() if incoming_id and incoming_id.strip() else str(
            uuid.uuid4()
        )
        request.state.request_id = request_id
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            duration_s = time.perf_counter() - start
            label = _route_label(request)
            metrics.observe_request(request.method, label, 500, duration_s)
            logger.exception(
                "Unhandled exception during request",
                extra={
                    "event": "http_request_error",
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": 500,
                    "duration_ms": round(duration_s * 1000, 3),
                },
            )
            return error_response(
                service_name=service_name,
                code="INTERNAL_ERROR",
                message="An unexpected internal error occurred.",
                request_id=request_id,
                status_code=500,
            )

        duration_s = time.perf_counter() - start
        label = _route_label(request)
        response.headers["X-Request-ID"] = request_id
        metrics.observe_request(request.method, label, response.status_code, duration_s)
        logger.info(
            "Handled HTTP request",
            extra={
                "event": "http_request",
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": round(duration_s * 1000, 3),
            },
        )
        return response

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        return error_response(
            service_name=service_name,
            code=exc.code,
            message=exc.message,
            request_id=get_request_id(request),
            status_code=exc.status_code,
            details=exc.details,
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        message = exc.detail if isinstance(exc.detail, str) else "Request failed"
        details = exc.detail if isinstance(exc.detail, dict) else {}
        return error_response(
            service_name=service_name,
            code=_http_code_name(exc.status_code),
            message=message,
            request_id=get_request_id(request),
            status_code=exc.status_code,
            details=details,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        return error_response(
            service_name=service_name,
            code="VALIDATION_ERROR",
            message="Request validation failed.",
            request_id=get_request_id(request),
            status_code=422,
            details={"errors": exc.errors()},
        )

    @app.get("/health", tags=["system"])
    async def health(request: Request) -> JSONResponse:
        return success_response(
            service_name=service_name,
            data={"status": "ok", "version": version},
            request_id=get_request_id(request),
        )

    @app.get("/ready", tags=["system"])
    async def ready(request: Request) -> JSONResponse:
        results: dict[str, dict[str, Any]] = {}
        all_ok = True
        for name, check_fn in app.state.readiness_checks.items():
            try:
                outcome = check_fn()
                if isinstance(outcome, Awaitable):
                    ok, detail = await outcome
                else:
                    ok, detail = outcome
            except Exception as exc:
                ok, detail = False, str(exc)
            results[name] = {"ok": ok, "detail": detail}
            if not ok:
                all_ok = False

        if not all_ok:
            return error_response(
                service_name=service_name,
                code="NOT_READY",
                message="One or more dependencies are not ready.",
                request_id=get_request_id(request),
                status_code=503,
                details={"checks": results},
            )
        return success_response(
            service_name=service_name,
            data={"status": "ready", "checks": results},
            request_id=get_request_id(request),
        )

    @app.get("/metrics", tags=["system"], include_in_schema=True)
    async def metrics_endpoint() -> PlainTextResponse:
        return PlainTextResponse(content=metrics.render(), media_type=PROMETHEUS_CONTENT_TYPE)

    return app
