"""Plain-JSON fallback when a routed provider rejects response_format, and REST network options."""
from __future__ import annotations

import json

import httpx
import pytest

from neeldesk.agents.llm import OpenAIClient
from neeldesk.exchange.rest import BinanceFuturesRest


@pytest.mark.asyncio
async def test_falls_back_to_plain_json_when_response_format_is_rejected(settings):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if "text" in body or "response_format" in body:
            return httpx.Response(
                400, json={"error": {"message": "invalid request: response_format is not supported"}}
            )
        return httpx.Response(
            200,
            json={
                "output": [{"type": "message", "content": [{"type": "output_text", "text": '{"ok": true}'}]}],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    http = httpx.AsyncClient(base_url="http://llm.test", transport=httpx.MockTransport(handler))
    client = OpenAIClient(settings, http=http)
    result = await client.call(
        role="technical",
        meeting_id="m1",
        system="sys",
        user="usr",
        schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
        schema_name="t",
    )
    assert result.parsed == {"ok": True}
    assert client._plain_json is True
    assert "text" not in seen[-1] and "response_format" not in seen[-1]
    assert "JSON Schema" in seen[-1]["instructions"]


def test_rest_client_builds_with_ipv4_only_and_connect_timeout(settings):
    rest = BinanceFuturesRest(settings)
    assert rest._client.timeout.connect >= 10.0


def test_short_connect_timeout_is_honoured_not_raised_to_the_read_timeout(settings):
    rest = BinanceFuturesRest(settings.model_copy(update={"binance_rest_connect_timeout": 4.0}))
    assert rest._client.timeout.connect == 4.0


def test_rest_keepalive_and_attempts_come_from_settings(settings):
    custom = settings.model_copy(
        update={"binance_rest_keepalive_seconds": 45.0, "binance_rest_max_attempts": 7}
    )
    rest = BinanceFuturesRest(custom)
    assert rest.max_attempts == 7
    pool = rest._client._transport._pool
    assert pool._keepalive_expiry == 45.0
    # An explicit argument still wins over the setting.
    assert BinanceFuturesRest(custom, max_attempts=2).max_attempts == 2
