"""Error envelope tests for `service.jsonapi.errors`."""

import json

from service.jsonapi.errors import JSONAPI_MEDIA_TYPE, error_response


def test_error_response_builds_valid_envelope():
    response = error_response(
        422,
        "invalid_query_parameter",
        "Unprocessable Entity",
        "bad",
        {"pointer": "/filter/q"},
    )
    assert response.status_code == 422
    assert response.media_type == JSONAPI_MEDIA_TYPE
    body = json.loads(response.body)
    assert body == {
        "jsonapi": {"version": "1.1"},
        "errors": [
            {
                "status": "422",
                "code": "invalid_query_parameter",
                "title": "Unprocessable Entity",
                "detail": "bad",
                "source": {"pointer": "/filter/q"},
            }
        ],
    }
