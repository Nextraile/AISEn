"""OpenAPI example bodies, built through the response models.

Every ``value`` here is ``model_validate(...).model_dump(mode="json")`` of a
literal, so a renamed or removed model field fails at import instead of the
example silently going stale. Only ``typing`` and ``pydantic`` are imported
transitively via ``service.schemas``; nothing here touches ``service.main``.
"""

from service.schemas import (
    HealthResponse,
    JournalsDocument,
    JSONAPIErrorResponse,
    ReadyResponse,
)


def _example(model, literal: dict) -> dict:
    return model.model_validate(literal).model_dump(mode="json")


def _error_example(literal: dict) -> dict:
    return (
        JSONAPIErrorResponse.model_validate(literal).model_dump(
            mode="json", exclude_none=True
        )
    )


JOURNALS_200 = _example(
    JournalsDocument,
    {
        "jsonapi": {"version": "1.1"},
        "links": {
            "self": (
                "http://localhost:8000/api/v1/journals?filter[q]=kecerdasan%20buatan"
                "&filter[threshold]=0.6&page[size]=10&page[number]=2"
            ),
            "first": (
                "http://localhost:8000/api/v1/journals?filter[q]=kecerdasan%20buatan"
                "&filter[threshold]=0.6&page[size]=10&page[number]=1"
            ),
            "last": (
                "http://localhost:8000/api/v1/journals?filter[q]=kecerdasan%20buatan"
                "&filter[threshold]=0.6&page[size]=10&page[number]=3"
            ),
            "prev": (
                "http://localhost:8000/api/v1/journals?filter[q]=kecerdasan%20buatan"
                "&filter[threshold]=0.6&page[size]=10&page[number]=1"
            ),
            "next": (
                "http://localhost:8000/api/v1/journals?filter[q]=kecerdasan%20buatan"
                "&filter[threshold]=0.6&page[size]=10&page[number]=3"
            ),
        },
        "meta": {
            "query": "kecerdasan buatan",
            "threshold": 0.6,
            "status": "full",
            "summary": (
                "Penelitian ini membahas penerapan kecerdasan buatan pada "
                "klasifikasi citra medis [1]."
            ),
            "summary_error": None,
            "best_score": None,
            "guidance": [],
            "page": {"size": 10, "number": 2, "total": 25},
        },
        "data": [
            {
                "type": "journals",
                "id": "12345",
                "attributes": {
                    "title": "Penerapan Kecerdasan Buatan pada Klasifikasi Citra Medis",
                    "authors": "Budi Santoso, Siti Aminah",
                    "abstract": (
                        "Penelitian ini menguji penerapan kecerdasan buatan untuk "
                        "mengklasifikasikan citra medis dan mengukur akurasinya."
                    ),
                    "url": "https://eprints2.undip.ac.id/id/eprint/12345/",
                    "date": "2024-06-15",
                },
                "meta": {"rank": 11, "score": 0.7821},
                "links": {
                    "self": "http://localhost:8000/api/v1/journals/12345"
                },
            }
        ],
    },
)

JOURNAL_ERRORS = {
    "429": {
        "description": "rate_limited error",
        "examples": {
            "rate_limited": {
                "summary": "The client exceeded its per-minute request budget.",
                "value": _error_example(
                    {
                        "jsonapi": {"version": "1.1"},
                        "errors": [
                            {
                                "status": "429",
                                "code": "rate_limited",
                                "title": "Too Many Requests",
                                "detail": (
                                    "Terlalu banyak permintaan. "
                                    "Silakan coba lagi sebentar lagi."
                                ),
                            }
                        ],
                    },
                ),
            }
        },
    },
    "406": {
        "description": "not_acceptable error",
        "examples": {
            "not_acceptable": {
                "summary": "The Accept header cannot be satisfied.",
                "value": _error_example(
                    {
                        "jsonapi": {"version": "1.1"},
                        "errors": [
                            {
                                "status": "406",
                                "code": "not_acceptable",
                                "title": "Not Acceptable",
                                "detail": "Header Accept tidak dapat dipenuhi.",
                                "source": {"header": "header: Accept"},
                            }
                        ],
                    },
                ),
            }
        },
    },
    "415": {
        "description": "unsupported_media_type error",
        "examples": {
            "unsupported_media_type": {
                "summary": "The Content-Type header carries an unsupported parameter.",
                "value": _error_example(
                    {
                        "jsonapi": {"version": "1.1"},
                        "errors": [
                            {
                                "status": "415",
                                "code": "unsupported_media_type",
                                "title": "Unsupported Media Type",
                                "detail": "Parameter Content-Type tidak didukung.",
                                "source": {"header": "header: Content-Type"},
                            }
                        ],
                    },
                ),
            }
        },
    },
    "422": {
        "description": "invalid_query_parameter error",
        "examples": {
            "invalid_query_parameter": {
                "summary": "A query parameter is missing or out of range.",
                "value": _error_example(
                    {
                        "jsonapi": {"version": "1.1"},
                        "errors": [
                            {
                                "status": "422",
                                "code": "invalid_query_parameter",
                                "title": "Unprocessable Entity",
                                "detail": "Input should be greater than or equal to 1",
                                "source": {"pointer": "/page/size"},
                            }
                        ],
                    },
                ),
            }
        },
    },
    "500": {
        "description": "internal_error error",
        "examples": {
            "internal_error": {
                "summary": "An unexpected error; quote the request id.",
                "value": _error_example(
                    {
                        "jsonapi": {"version": "1.1"},
                        "errors": [
                            {
                                "status": "500",
                                "code": "internal_error",
                                "title": "Internal Server Error",
                                "detail": "Terjadi kesalahan internal. Coba lagi.",
                                "source": {"pointer": ""},
                                "meta": {"request_id": "516e24fb338c"},
                            }
                        ],
                    },
                ),
            },
            "missing_identity": {
                "summary": "A result has no identity to build an id from.",
                "value": _error_example(
                    {
                        "jsonapi": {"version": "1.1"},
                        "errors": [
                            {
                                "status": "500",
                                "code": "missing_identity",
                                "title": "Internal Server Error",
                                "detail": (
                                    "Jurnal tanpa identitas tidak dapat ditampilkan."
                                ),
                                "source": {"pointer": "/data"},
                                "meta": {"request_id": "516e24fb338c"},
                            }
                        ],
                    },
                ),
            },
        },
    },
}

READY_200 = _example(
    ReadyResponse,
    {
        "status": "ok",
        "documents": 47993,
        "metric": "cosine",
        "model": (
            "sentence-transformers/"
            "paraphrase-multilingual-MiniLM-L12-v2"
        ),
        "max_seq_length": 128,
        "max_position_embeddings": 512,
        "embed_dtype": "float16",
        "embed_max_seq_length": 128,
        "collection_embed_dtype": "float16",
        "collection_embed_max_seq_length": 128,
        "version": "0.3.0",
        "uptime_s": 625.1,
        "llm_configured": True,
        "last_ingest": None,
        "oai_sync_failure": None,
        "problems": [],
    },
)

READY_503 = _example(
    ReadyResponse,
    {
        "status": "not_ready",
        "documents": 0,
        "metric": None,
        "model": (
            "sentence-transformers/"
            "paraphrase-multilingual-MiniLM-L12-v2"
        ),
        "max_seq_length": None,
        "max_position_embeddings": None,
        "embed_dtype": None,
        "embed_max_seq_length": None,
        "collection_embed_dtype": None,
        "collection_embed_max_seq_length": None,
        "version": "0.3.0",
        "uptime_s": 12.4,
        "llm_configured": False,
        "last_ingest": None,
        "oai_sync_failure": None,
        "problems": ["collection is empty"],
    },
)

HEALTH_200 = _example(
    HealthResponse,
    {
        "status": "ok",
        "version": "0.3.0",
        "uptime_s": 625.1,
    },
)
