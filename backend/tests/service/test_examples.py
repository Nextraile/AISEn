"""Example payloads in the OpenAPI document validate against their models."""

from service.main import app
from service.schemas import (
    HealthResponse,
    JSONAPIErrorResponse,
    JournalsDocument,
    ReadyResponse,
)


def _journal_get(doc):
    return doc["paths"]["/api/v1/journals"]["get"]


def test_journal_200_example_validates_against_model(make_api_client):
    make_api_client()
    examples = _journal_get(app.openapi())["responses"]["200"]["content"][
        "application/vnd.api+json"
    ]["examples"]
    assert examples
    for entry in examples.values():
        validated = JournalsDocument.model_validate(entry["value"])
        assert validated.model_dump(mode="json") == entry["value"]


def test_journal_error_examples_validate_against_model(make_api_client):
    make_api_client()
    responses = _journal_get(app.openapi())["responses"]
    for status in ("429", "406", "415", "422", "500"):
        examples = responses[status]["content"]["application/vnd.api+json"][
            "examples"
        ]
        assert examples
        for entry in examples.values():
            validated = JSONAPIErrorResponse.model_validate(entry["value"])
            assert (
                validated.model_dump(mode="json", exclude_none=True) == entry["value"]
            )


def test_ready_examples_validate_against_model(make_api_client):
    make_api_client()
    responses = app.openapi()["paths"]["/ready"]["get"]["responses"]
    for status in ("200", "503"):
        examples = responses[status]["content"]["application/json"]["examples"]
        assert examples
        for entry in examples.values():
            validated = ReadyResponse.model_validate(entry["value"])
            assert validated.model_dump(mode="json") == entry["value"]


def test_health_example_validates_against_model(make_api_client):
    make_api_client()
    examples = app.openapi()["paths"]["/health"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["examples"]
    assert examples
    for entry in examples.values():
        validated = HealthResponse.model_validate(entry["value"])
        assert validated.model_dump(mode="json") == entry["value"]
