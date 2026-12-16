"""HTTP middleware and exception handlers for the search API.

`request_context` tags every request with an id and adds the security headers.
`unhandled_exception` turns an unexpected error into a JSON:API 500 that
carries the request id, and `media_type_error` renders a `MediaTypeError`
raised outside the route body (dependencies). The application registers all
three in `service/main.py`.
"""

import re
import time
import uuid

from fastapi import Request
from fastapi.responses import JSONResponse

from common.log import configure_logging
from service.jsonapi.errors import error_response
from service.jsonapi.media import MediaTypeError

log = configure_logging("aisen.search")

_REQUEST_ID_VALID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Security response headers, sent on every response. Swagger UI and ReDoc
# pages cannot run under the strict CSP (they load scripts and styles from
# the CDN and inject inline data), so their own paths get a relaxed policy.
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}
_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
    "base-uri 'self'; form-action 'self'"
)
_DOCS_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)
_DOCS_PATHS = frozenset({"/docs", "/redoc", "/openapi.json"})


async def request_context(request: Request, call_next):
    """Tag every request with an id and log one line per completed request.

    The id is echoed back in `X-Request-ID` and appears in the 500 body, so a
    user can quote one string that ties their report to this log.
    """
    request_id = request.headers.get("X-Request-ID")
    if not request_id or not _REQUEST_ID_VALID.match(request_id):
        request_id = uuid.uuid4().hex[:12]
    request.state.request_id = request_id
    started = time.perf_counter()

    try:
        response = await call_next(request)
    except Exception:  # noqa: BLE001 - logged with the id, re-raised to the handle
        log.exception(
            "request failed",
            extra={"event": "service_request_failed", "extra_data": {
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
            }},
        )
        raise

    duration_ms = (time.perf_counter() - started) * 1000
    response.headers["X-Request-ID"] = request_id
    for name, value in _SECURITY_HEADERS.items():
        response.headers[name] = value
    response.headers["Content-Security-Policy"] = (
        _DOCS_CONTENT_SECURITY_POLICY
        if request.url.path in _DOCS_PATHS
        else _CONTENT_SECURITY_POLICY
    )
    log.info(
        "request",
        extra={"event": "service_request_completed", "extra_data": {
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
            "status": response.status_code,
            "duration_ms": round(duration_ms),
        }},
    )
    return response


async def unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
    """Turn an unexpected error into a JSON:API 500 that carries the request id."""
    request_id = getattr(request.state, "request_id", "-")
    log.exception(
        "unhandled error",
        extra={"event": "service_unhandled_error", "extra_data": {"request_id": request_id}},
        exc_info=exc,
    )
    return error_response(
        status=500,
        code="internal_error",
        title="Internal Server Error",
        detail="Terjadi kesalahan internal. Coba lagi.",
        source={"pointer": ""},
        request_id=request_id,
    )


async def media_type_error(request: Request, exc: MediaTypeError) -> JSONResponse:
    """Render a `MediaTypeError` raised outside the route body (dependencies).

    The route catches this itself for the media-type checks, but a dependency
    runs before that `try`, so a bad query parameter would otherwise fall
    through to the catch-all 500 handler.
    """
    return exc.response
