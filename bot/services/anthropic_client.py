"""Direct bounded Anthropic Messages API transport; retry belongs to the ledger caller."""

from __future__ import annotations

import time
from typing import Any

import aiohttp


class ProviderError(RuntimeError):
    """Provider failure; ``kind`` drives retry/circuit-breaker policy, ``uncertain`` means possibly billed."""

    def __init__(self, kind: str, status: int = 0, *, uncertain: bool = False) -> None:
        # Never retain provider bodies: they can echo user content or credentials.
        self.kind, self.status, self.uncertain = kind, status, uncertain
        super().__init__(f"AI provider error ({kind}, HTTP {status})")


def classify_error(status: int, payload: dict[str, Any]) -> str:
    """Map an HTTP error to ``credit``, ``auth``, ``transient`` or ``request``."""
    error = payload.get("error", {})
    if not isinstance(error, dict):
        error = {}
    kind = str(error.get("type", ""))
    message = str(error.get("message", "")).lower()
    credit_reasons = (
        "credit balance is too low",
        "insufficient credit",
        "credit balance exhausted",
        "monthly spend limit",
        "spending limit",
        "spend limit exceeded",
        "usage tier limit",
        "billing hard limit",
    )
    if (
        kind == "billing_error"
        or status == 402
        or any(reason in message for reason in credit_reasons)
    ):
        return "credit"
    if status in (401, 403):
        return "auth"
    if status == 429 or status >= 500:
        return "transient"
    return "request"


class AnthropicClient:
    """Minimal async client for the Anthropic Messages and Models endpoints."""

    BASE_URL = "https://api.anthropic.com/v1"

    def __init__(
        self,
        api_key: str,
        *,
        workspace_id: str = "",
        timeout: float = 20,
        base_url: str | None = None,
    ) -> None:
        self.api_key = api_key
        self.workspace_id = workspace_id
        self.timeout = timeout
        self.base_url = base_url or self.BASE_URL

    def headers(self) -> dict[str, str]:
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2026-10-21",
            "Content-Type": "application/json",
        }
        if self.workspace_id:
            headers["anthropic-workspace-id"] = self.workspace_id
        return headers

    @staticmethod
    def request_body(
        *,
        model: str,
        effort: str,
        max_tokens: int,
        messages: list[dict[str, str]],
        system_prompt: str | None = None,
    ) -> dict[str, Any]:
        systems = [system_prompt] if system_prompt else []
        turns = []
        for message in messages:
            role, content = message.get("role"), message.get("content", "")
            if not isinstance(content, str):
                raise ValueError("Only bounded text messages are supported")
            if role == "system":
                systems.append(content)
            elif role in ("user", "assistant"):
                turns.append({"role": role, "content": content})
            else:
                raise ValueError("Unsupported AI message role")
        if not turns:
            raise ValueError("At least one conversation turn is required")
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": turns,
            "output_config": {"effort": effort},
            "thinking": {"type": "adaptive"},
        }
        if systems:
            body["system"] = "\n\n".join(systems)
        return body

    @staticmethod
    def normalize_response(payload: dict[str, Any]) -> dict[str, Any]:
        content = "".join(
            str(block.get("text", ""))
            for block in payload.get("content", [])
            if block.get("type") == "text"
        )
        stop = payload.get("stop_reason")
        if not content and stop != "refusal":
            raise ProviderError("empty", uncertain=True)
        return {
            "content": content,
            "model": payload.get("model"),
            "provider": "anthropic",
            "finish_reason": stop,
            "usage": payload.get("usage"),
            "response_time": 0.0,
        }

    async def models(self) -> set[str]:
        models: set[str] = set()
        after: str | None = None
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self.timeout)
        ) as session:
            for _ in range(10):
                params = {"limit": "100"}
                if after:
                    params["after_id"] = after
                async with session.get(
                    f"{self.base_url}/models", headers=self.headers(), params=params
                ) as response:
                    data = await response.json(content_type=None)
                    if response.status != 200:
                        raise ProviderError(classify_error(response.status, data), response.status)
                    models.update(row["id"] for row in data.get("data", []))
                    if not data.get("has_more"):
                        return models
                    after = data.get("last_id")
        raise ProviderError("models_incomplete")

    async def generate(
        self,
        *,
        messages: list[dict[str, str]],
        model: str,
        effort: str,
        max_tokens: int,
        system_prompt: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        body = self.request_body(
            model=model,
            effort=effort,
            max_tokens=max_tokens,
            messages=messages,
            system_prompt=system_prompt,
        )
        start = time.monotonic()
        try:
            async with (
                aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=timeout or self.timeout)
                ) as session,
                session.post(
                    f"{self.base_url}/messages", headers=self.headers(), json=body
                ) as response,
            ):
                try:
                    data = await response.json(content_type=None)
                except (ValueError, aiohttp.ContentTypeError):
                    raise ProviderError("malformed", response.status, uncertain=True) from None
                if response.status != 200:
                    raise ProviderError(
                        classify_error(response.status, data),
                        response.status,
                        uncertain=response.status >= 500,
                    )
                result = self.normalize_response(data)
                result["response_time"] = time.monotonic() - start
                return result
        except (TimeoutError, aiohttp.ClientError):
            raise ProviderError("transient", uncertain=True) from None
