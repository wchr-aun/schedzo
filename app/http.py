"""HTTP error sanitization, request diagnostics, and security middleware."""

from collections.abc import Awaitable, Callable
from hmac import compare_digest
from time import monotonic
from uuid import uuid6

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import iter_route_contexts
from starlette.routing import Match

from app.observability import get_logger
from app.request_bounds import RequestBoundsMiddleware
from app.transport_security import TransportSecurityMiddleware

logger = get_logger(__name__)
# Monzo delivers webhooks directly; the URL token authenticates them. Only this
# exact path is exempt from the BFF key.
MONZO_WEBHOOK_PATH = "/monzo-webhook"


def register_exception_handlers(application: FastAPI) -> None:
    @application.exception_handler(RequestValidationError)
    async def sanitized_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Never return submitted input, exception context, or attacker-controlled
        # field names. Preserve only the validation category and input source.
        detail = [
            {
                "loc": [error["loc"][0]] if error.get("loc") else [],
                "type": error["type"],
                "msg": "Invalid request data",
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            {"detail": detail},
            status_code=422,
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    @application.exception_handler(Exception)
    async def sanitized_server_error(request: Request, exc: Exception) -> JSONResponse:
        response = JSONResponse({"detail": "Internal server error"}, status_code=500)
        add_security_headers(response, request)
        return response


def register_http_middleware(application: FastAPI, *, production: bool) -> None:
    @application.middleware("http")
    async def log_request_failures(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = getattr(request.state, "request_id", None) or uuid6().hex
        request.state.request_id = request_id
        started_at = monotonic()
        path = request.url.path
        if path != MONZO_WEBHOOK_PATH and path.rstrip("/") == MONZO_WEBHOOK_PATH:
            # Webhook URLs carry a secret in the query string. Never let a
            # trailing-slash redirect echo it back in a Location header.
            response = JSONResponse(status_code=404, content={"detail": "Not Found"})
            response.headers["X-Request-ID"] = request_id
            add_security_headers(response, request)
            logger.warning(
                "request_rejected request_id=%s reason=webhook_path_variant method=%s",
                request_id,
                request.method,
            )
            return response
        api_key_exempt_path = path.rstrip("/") or "/"
        if path != MONZO_WEBHOOK_PATH and api_key_exempt_path not in {
            "/health",
            "/monzo-callback",
            "/docs",
            "/redoc",
            "/openapi.json",
        }:
            supplied_key = request.headers.get("X-BFF-API-Key", "")
            expected_key = request.app.state.resources.settings.bff_api_key
            if not supplied_key or not compare_digest(supplied_key, expected_key):
                response = JSONResponse(
                    status_code=401, content={"detail": "Invalid or missing BFF key"}
                )
                response.headers["X-Request-ID"] = request_id
                add_security_headers(response, request)
                logger.warning(
                    "request_rejected request_id=%s reason=invalid_bff_key method=%s path=%s",
                    request_id,
                    request.method,
                    request.url.path,
                )
                return response
        client_host = request.client.host if request.client is not None else "unknown"
        if not request.app.state.resources.request_rate_limiter.allow(client_host):
            response = JSONResponse(
                status_code=429, content={"detail": "Too many requests"}
            )
            response.headers["X-Request-ID"] = request_id
            response.headers["Retry-After"] = "60"
            add_security_headers(response, request)
            logger.warning(
                "request_rejected request_id=%s reason=rate_limited method=%s path=%s",
                request_id,
                request.method,
                request.url.path,
            )
            return response
        route = _route_template(request)
        logger.info(
            "endpoint_entered request_id=%s method=%s endpoint=%s",
            request_id,
            request.method,
            route,
        )
        try:
            response = await call_next(request)
        except Exception as exc:
            logger.error(
                "request_failed request_id=%s method=%s path=%s "
                "exception_type=%s duration_ms=%d",
                request_id,
                request.method,
                request.url.path,
                type(exc).__name__,
                round((monotonic() - started_at) * 1000),
            )
            raise

        response.headers["X-Request-ID"] = request_id
        add_security_headers(response, request)
        logger.info(
            "request_completed request_id=%s method=%s path=%s status_code=%d duration_ms=%d",
            request_id,
            request.method,
            request.url.path,
            response.status_code,
            round((monotonic() - started_at) * 1000),
        )
        expired_access_token = (
            getattr(request.state, "authentication_failure_reason", None)
            == "access_token_expired"
        )
        if response.status_code >= 400 and not expired_access_token:
            log = logger.error if response.status_code >= 500 else logger.warning
            log(
                "request_completed_with_error request_id=%s method=%s path=%s "
                "status_code=%d duration_ms=%d",
                request_id,
                request.method,
                request.url.path,
                response.status_code,
                round((monotonic() - started_at) * 1000),
            )
        return response

    application.add_middleware(RequestBoundsMiddleware)
    application.add_middleware(TransportSecurityMiddleware, production=production)


def add_security_headers(response: Response, request: Request) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.url.scheme == "https":
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )


def _route_template(request: Request) -> str:
    """Return the matched route pattern without logging path parameter values."""
    for route in iter_route_contexts(request.app.routes):
        match, _ = route.matches(request.scope)
        if match == Match.FULL:
            return getattr(route, "path", "unmatched")
    return "unmatched"
