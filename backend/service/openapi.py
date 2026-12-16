"""OpenAPI document builder for the search API.

`_custom_openapi` takes the application it describes and returns the cached
schema; `service/main.py` installs it with `app.openapi = lambda:
_custom_openapi(app)`. The models and the example payloads come from
`service/schemas.py` and `service/examples.py`.
"""

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

from service import examples, schemas
from service.jsonapi.protocol import JournalParams


def _custom_openapi(target_app: FastAPI) -> dict:
    if target_app.openapi_schema:
        return target_app.openapi_schema
    schema = get_openapi(
        title=target_app.title,
        version=target_app.version,
        description=target_app.description,
        routes=target_app.routes,
    )
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    for name, model in vars(schemas).items():
        if not isinstance(model, type) or not hasattr(model, "model_fields"):
            continue
        if model.__module__ != schemas.__name__:
            continue
        model_schema = model.model_json_schema(
            ref_template="#/components/schemas/{model}"
        )
        for def_name, def_schema in model_schema.pop("$defs", {}).items():
            components.setdefault(def_name, def_schema)
        components[name] = model_schema

    journal_get = schema["paths"]["/api/v1/journals"]["get"]
    param_properties = JournalParams.model_json_schema()["properties"]
    parameters = []
    for field_name, field in JournalParams.model_fields.items():
        property_schema = {
            key: value
            for key, value in param_properties[field.alias].items()
            if key not in ("title", "description")
        }
        parameters.append(
            {
                "name": field.alias,
                "in": "query",
                "required": field.is_required(),
                "description": field.description,
                "schema": property_schema,
            }
        )
    journal_get["parameters"] = parameters

    vendor = "application/vnd.api+json"
    journal_get["responses"]["200"] = {
        "description": "The filtered journals collection, sliced to the requested page.",
        "content": {
            vendor: {
                "schema": {"$ref": "#/components/schemas/JournalsDocument"},
                "examples": {
                    "full_page": {
                        "summary": "One resource on page 2 with an AI summary.",
                        "value": examples.JOURNALS_200,
                    }
                },
            }
        },
    }
    for status, block in examples.JOURNAL_ERRORS.items():
        journal_get["responses"][status] = {
            "description": block["description"],
            "content": {
                vendor: {
                    "schema": {"$ref": "#/components/schemas/JSONAPIErrorResponse"},
                    "examples": block["examples"],
                }
            },
        }

    ready_get = schema["paths"]["/ready"]["get"]
    ready_get["responses"]["200"] = {
        "description": "Service is ready and the collection is usable.",
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/ReadyResponse"},
                "examples": {
                    "ready": {
                        "summary": "Collection usable; empty problems list.",
                        "value": examples.READY_200,
                    }
                },
            }
        },
    }
    ready_get["responses"].setdefault("503", {"description": "Service not ready"})
    ready_get["responses"]["503"]["content"] = {
        "application/json": {
            "schema": {"$ref": "#/components/schemas/ReadyResponse"},
            "examples": {
                "not_ready": {
                    "summary": "Collection empty; problems populated.",
                    "value": examples.READY_503,
                }
            },
        }
    }

    health_get = schema["paths"]["/health"]["get"]
    health_get["responses"]["200"] = {
        "description": "Service is alive.",
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/HealthResponse"},
                "examples": {
                    "alive": {
                        "summary": "Process up and serving HTTP.",
                        "value": examples.HEALTH_200,
                    }
                },
            }
        },
    }

    target_app.openapi_schema = schema
    return schema
