"""OpenAPI must let API clients enter USSO API keys in Swagger UI."""

from main import app


def effective_security(schema: dict, path: str, method: str) -> list[dict]:
    return schema["paths"][path][method].get("security", schema.get("security", []))


def test_openapi_documents_usso_api_key_authentication() -> None:
    schema = app.openapi()

    assert schema["components"]["securitySchemes"]["ApiKeyAuth"] == {
        "type": "apiKey",
        "in": "header",
        "name": "x-api-key",
    }
    assert schema["components"]["securitySchemes"]["BearerAuth"] == {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "JWT",
    }
    assert schema["security"] == [
        {"ApiKeyAuth": []},
        {"BearerAuth": []},
    ]
    assert effective_security(schema, "/api/shop/v1/products", "get") == schema[
        "security"
    ]
    assert effective_security(schema, "/api/shop/v1/products/public", "get") == []
    assert effective_security(schema, "/api/shop/v1/health", "get") == []
    assert effective_security(
        schema, "/api/shop/v1/rewards/webhooks/usso-refer", "post"
    ) == [{"USSOWebhookSecret": []}]
