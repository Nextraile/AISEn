"""JSON:API 1.1 error envelopes for the journals collection."""

from fastapi.responses import JSONResponse

JSONAPI_MEDIA_TYPE = "application/vnd.api+json"


def error_response(
    status: int,
    code: str,
    title: str,
    detail: str,
    source: dict | None,
    request_id: str | None = None,
    headers: dict | None = None,
) -> JSONResponse:
    """Build the JSON:API error envelope. `data` and `errors` never coexist."""
    error = {
        "status": str(status),
        "code": code,
        "title": title,
        "detail": detail,
    }
    if source is not None:
        error["source"] = source
    if request_id is not None:
        error["meta"] = {"request_id": request_id}
    response_headers = dict(headers or {})
    if request_id is not None:
        response_headers["X-Request-ID"] = request_id
    return JSONResponse(
        status_code=status,
        content={"jsonapi": {"version": "1.1"}, "errors": [error]},
        headers=response_headers or None,
        media_type=JSONAPI_MEDIA_TYPE,
    )


def journal_query_error(loc: tuple, message: str) -> JSONResponse:
    """422 for a bad query parameter, with the pointer to the offending one.

    `loc` is the pydantic location, e.g. `("filter[q]",)` or
    `("page[size]",)`; the alias already carries the JSON:API spelling, so
    the pointer is just the alias with `/` in place of the brackets.
    """
    alias = str(loc[0])
    pointer = "/" + alias.replace("[", "/").replace("]", "")
    return error_response(
        422,
        "invalid_query_parameter",
        "Unprocessable Entity",
        message,
        {"pointer": pointer},
    )
