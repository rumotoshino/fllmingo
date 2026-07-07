import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app import main


@pytest.mark.asyncio
async def test_anthropic_messages_endpoint_missing_now():
    """Task 1: this should fail until /v1/messages exists and speaks Anthropic."""

    @asynccontextmanager
    async def fake_lifespan(app):
        yield

    with (
        patch.object(main, "lifespan", fake_lifespan),
        patch.object(main, "load_config", lambda: None),
        patch.object(main.db, "init_db", AsyncMock()),
        patch.object(main, "verify_auth", AsyncMock(return_value=None)),
        patch.object(main, "route_request", AsyncMock(return_value=[])),
    ):
        app = main.FastAPI(title="FLLMingo", version="test", lifespan=fake_lifespan)
        app.middleware_stack = None
        app.router.routes = main.app.router.routes

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/v1/messages",
                json={
                    "model": "deepseek/deepseek-v4-pro",
                    "system": "you are helpful",
                    "messages": [
                        {"role": "user", "content": "hello"}
                    ],
                    "max_tokens": 8,
                },
            )

    assert resp.status_code == 200
    body = resp.json()
    assert body["type"] == "message"
    assert body["role"] == "assistant"
    assert isinstance(body["content"], list)
    assert body["usage"]["input_tokens"] >= 0
