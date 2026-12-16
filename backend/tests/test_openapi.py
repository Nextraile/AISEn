from service.main import app


def _journal_get(doc):
    return doc["paths"]["/api/v1/journals"]["get"]


def _ref(schema):
    return schema["$ref"]


def test_parameters_injected(make_api_client):
    make_api_client()
    params = _journal_get(app.openapi())["parameters"]
    names = [p["name"] for p in params]
    assert names == [
        "filter[q]",
        "filter[threshold]",
        "page[size]",
        "page[number]",
    ]
    by_name = {p["name"]: p for p in params}
    assert by_name["filter[q]"]["required"] is True
    assert by_name["filter[threshold]"]["required"] is False
    assert by_name["page[size]"]["required"] is False
    assert by_name["page[number]"]["required"] is False
    assert by_name["filter[q]"]["description"]


def test_filter_q_documents_max_length(make_api_client):
    make_api_client()
    params = _journal_get(app.openapi())["parameters"]
    by_name = {p["name"]: p for p in params}
    assert by_name["filter[q]"]["schema"]["maxLength"] == 512


def test_200_content_ref(make_api_client):
    make_api_client()
    content = _journal_get(app.openapi())["responses"]["200"]["content"]
    assert "application/vnd.api+json" in content
    assert _ref(content["application/vnd.api+json"]["schema"]) == (
        "#/components/schemas/JournalsDocument"
    )


def test_error_responses_ref(make_api_client):
    make_api_client()
    responses = _journal_get(app.openapi())["responses"]
    for status in ("406", "415", "422", "500"):
        schema = responses[status]["content"]["application/vnd.api+json"]["schema"]
        assert _ref(schema) == "#/components/schemas/JSONAPIErrorResponse"


def test_ready_503_ref(make_api_client):
    make_api_client()
    responses = app.openapi()["paths"]["/ready"]["get"]["responses"]
    schema = responses["503"]["content"]["application/json"]["schema"]
    assert _ref(schema) == "#/components/schemas/ReadyResponse"


def test_health_documented(make_api_client):
    make_api_client()
    get = app.openapi()["paths"]["/health"]["get"]
    schema = get["responses"]["200"]["content"]["application/json"]["schema"]
    assert _ref(schema) == "#/components/schemas/HealthResponse"


def test_document_cached(make_api_client):
    make_api_client()
    assert app.openapi() is app.openapi()


def test_live_body_members(make_api_client):
    client = make_api_client()
    resp = client.get("/api/v1/journals", params={"filter[q]": "x"})
    assert resp.status_code == 200
    assert set(resp.json()) == {"jsonapi", "links", "meta", "data"}


def test_journal_200_example_validates_against_model(make_api_client):
    from service.schemas import JournalsDocument

    make_api_client()
    examples = _journal_get(app.openapi())["responses"]["200"]["content"][
        "application/vnd.api+json"
    ]["examples"]
    assert examples
    for entry in examples.values():
        validated = JournalsDocument.model_validate(entry["value"])
        assert validated.model_dump(mode="json") == entry["value"]


def test_journal_error_examples_validate_against_model(make_api_client):
    from service.schemas import JSONAPIErrorResponse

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
    from service.schemas import ReadyResponse

    make_api_client()
    responses = app.openapi()["paths"]["/ready"]["get"]["responses"]
    for status in ("200", "503"):
        examples = responses[status]["content"]["application/json"]["examples"]
        assert examples
        for entry in examples.values():
            validated = ReadyResponse.model_validate(entry["value"])
            assert validated.model_dump(mode="json") == entry["value"]


def test_health_example_validates_against_model(make_api_client):
    from service.schemas import HealthResponse

    make_api_client()
    examples = app.openapi()["paths"]["/health"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["examples"]
    assert examples
    for entry in examples.values():
        validated = HealthResponse.model_validate(entry["value"])
        assert validated.model_dump(mode="json") == entry["value"]
