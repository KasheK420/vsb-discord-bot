"""Trusted task policy. Prompt text never participates in model selection."""

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Route:
    provider: str
    model: str
    effort: str | None
    max_tokens: int
    input_limit: int


GROQ_MODELS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")
GROQ_PERSONA_MODELS = ("qwen/qwen3.8-27b", *GROQ_MODELS)


def groq_persona_routes(primary: str) -> list[Route]:
    """Closed-room policy: a configured priced model, then stable Groq backups."""
    chosen = primary if primary in GROQ_PERSONA_MODELS else GROQ_MODELS[0]
    models = dict.fromkeys((chosen, *GROQ_MODELS))
    return [
        Route(
            "groq",
            model,
            None,
            2048 if model == GROQ_MODELS[1] else 4096,
            6000 if model == GROQ_MODELS[1] else 12000,
        )
        for model in models
    ]


SHORT_PURPOSES = frozenset({"intent", "moderation", "sentiment", "extraction", "classification"})
HELPER_PURPOSES = SHORT_PURPOSES | {
    "memory",
    "summary",
    "welcome",
    "price_intro",
    "deal_line",
    "channel_banter",
    "diag_functest",
    "diagnostics",
}
COMPLEX_PURPOSES = frozenset({"analysis", "code_analysis"})


def select_route(
    purpose: str = "chat",
    *,
    authorized_complex: bool = False,
    admin_override: bool = False,
    spend_micro: int = 0,
    explicit_model: str | None = None,
    fallback: bool = False,
) -> Route:
    helper = purpose in HELPER_PURPOSES
    if fallback or (explicit_model and not explicit_model.startswith("claude-")):
        # Legacy explicit Groq choices remain explicit; prices/availability are
        # checked before dispatch. They never silently select a Claude model.
        aliases = {"gpt-oss-120b": GROQ_MODELS[0], "gpt-oss-20b": GROQ_MODELS[1]}
        chosen = aliases.get(explicit_model, explicit_model) if explicit_model else None
        chosen = chosen or GROQ_MODELS[1 if helper else 0]
        small = chosen == GROQ_MODELS[1]
        return Route("groq", chosen, None, 2048 if small else 4096, 6000 if small else 12000)
    if helper:
        return Route(
            "anthropic",
            "claude-haiku-5-5",
            "high",
            1024 if purpose in SHORT_PURPOSES else 2048,
            12000,
        )
    if (
        purpose in COMPLEX_PURPOSES
        and authorized_complex
        and (spend_micro <= 160000000 or admin_override)
    ):
        return Route("anthropic", "claude-opus-5-5", "medium", 8192, 24000)
    if purpose == "chat" and spend_micro > 160000000:
        return Route("anthropic", "claude-haiku-5-5", "high", 4096, 12000)
    return Route("anthropic", "claude-sonnet-5-5", "high", 4096, 12000)


def with_model(route: Route, model: str) -> Route:
    """Configuration may change an identifier; unknown pricing fails closed."""
    return replace(route, model=model)


def bound_history(messages: list[dict[str, str]], limit: int) -> tuple[list[dict[str, str]], int]:
    """Drop oldest conversation turns, preserving every system rule and latest user.

    The byte bound includes all text plus generous per-turn/protocol overhead.
    No tool/image inputs, cache hit assumptions, or chars-per-token guesses.
    """
    bounded = list(messages)

    def upper() -> int:
        return 512 + sum(len(m["content"].encode("utf-8")) + 128 for m in bounded)

    while upper() > limit:
        user_indexes = [i for i, m in enumerate(bounded) if m["role"] == "user"]
        if not user_indexes:
            break
        latest = user_indexes[-1]
        oldest = next(
            (i for i, m in enumerate(bounded) if i < latest and m["role"] != "system"), None
        )
        if oldest is None:
            break
        del bounded[oldest]
        # Avoid an orphan assistant turn as the conversation's new prefix.
        while True:
            first = next((i for i, m in enumerate(bounded) if m["role"] != "system"), None)
            if first is None or bounded[first]["role"] != "assistant":
                break
            del bounded[first]
    return bounded, upper()
