import pytest

from bot.services.anthropic_client import AnthropicClient, ProviderError, classify_error


def test_request_normalization_moves_system_and_keeps_history():
    body = AnthropicClient.request_body(
        model="claude-opus-5-5",
        effort="medium",
        max_tokens=8192,
        messages=[
            {"role": "system", "content": "context"},
            {"role": "user", "content": "one"},
            {"role": "assistant", "content": "two"},
            {"role": "user", "content": "three"},
        ],
        system_prompt="rules",
    )
    assert body["system"] == "rules\n\ncontext"
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    assert body["output_config"] == {"effort": "medium"}
    assert body["thinking"] == {"type": "adaptive"}
    assert body["max_tokens"] == 8192
    assert "temperature" not in body
    assert "tools" not in body


def test_response_collects_text_blocks_and_keeps_refusal():
    out = AnthropicClient.normalize_response(
        {
            "model": "claude-sonnet-5-5",
            "content": [
                {"type": "thinking", "thinking": "private"},
                {"type": "text", "text": "a"},
                {"type": "text", "text": "b"},
            ],
            "stop_reason": "refusal",
            "usage": {"input_tokens": 3, "output_tokens": 4},
        }
    )
    assert out["content"] == "ab"
    assert out["finish_reason"] == "refusal"
    assert out["provider"] == "anthropic"


@pytest.mark.parametrize(
    "status,body,kind",
    [
        (402, {"type": "billing_error"}, "credit"),
        (
            400,
            {"type": "invalid_request_error", "message": "Your credit balance is too low"},
            "credit",
        ),
        (429, {"type": "rate_limit_error", "message": "monthly spend limit exceeded"}, "credit"),
        (429, {"type": "rate_limit_error", "message": "too many requests"}, "transient"),
        (503, {"type": "api_error"}, "transient"),
        (401, {"type": "authentication_error"}, "auth"),
        (400, {"type": "invalid_request_error", "message": "effort unsupported"}, "request"),
    ],
)
def test_credit_errors_are_not_all_429s(status, body, kind):
    assert classify_error(status, {"error": body}) == kind


def test_empty_response_is_uncertain_provider_error():
    with pytest.raises(ProviderError):
        AnthropicClient.normalize_response({"content": [], "stop_reason": "end_turn"})


@pytest.mark.asyncio
async def test_actual_http_transport_headers_body_usage_and_multiple_text_blocks():
    from aiohttp import web

    observed = {}

    async def endpoint(request):
        observed["headers"] = dict(request.headers)
        observed["body"] = await request.json()
        return web.json_response(
            {
                "model": "claude-opus-5-5",
                "content": [{"type": "text", "text": "hello "}, {"type": "text", "text": "world"}],
                "usage": {"input_tokens": 15, "output_tokens": 30},
                "stop_reason": "end_turn",
            }
        )

    app = web.Application()
    app.router.add_post("/messages", endpoint)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        client = AnthropicClient(
            "synthetic", workspace_id="test-workspace", base_url=f"http://127.0.0.1:{port}"
        )
        result = await client.generate(
            messages=[{"role": "user", "content": "hi"}],
            system_prompt="rules",
            model="claude-opus-5-5",
            effort="medium",
            max_tokens=8192,
        )
        assert result["content"] == "hello world"
        assert result["usage"]["output_tokens"] == 30
        assert observed["headers"]["anthropic-workspace-id"] == "test-workspace"
        assert observed["headers"]["anthropic-version"] == "2026-10-21"
        assert observed["body"]["thinking"] == {"type": "adaptive"}
        assert observed["body"]["system"] == "rules"
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_http_timeout_remains_uncertain_and_does_not_retry_inside_transport():
    import asyncio

    from aiohttp import web

    count = 0

    async def endpoint(request):
        nonlocal count
        count += 1
        await asyncio.sleep(0.1)
        return web.json_response({})

    app = web.Application()
    app.router.add_post("/messages", endpoint)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        client = AnthropicClient("synthetic", base_url=f"http://127.0.0.1:{port}", timeout=0.02)
        with pytest.raises(ProviderError) as caught:
            await client.generate(
                messages=[{"role": "user", "content": "hi"}],
                model="claude-haiku-5-5",
                effort="high",
                max_tokens=1024,
            )
        assert caught.value.kind == "transient"
        assert caught.value.uncertain
        assert count == 1
    finally:
        await runner.cleanup()
