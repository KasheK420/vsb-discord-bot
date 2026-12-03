"""Module-level AI helpers (ask, moderate, translate, explain, improve, reply) over the shared AIService."""

import logging
from typing import Any

from ..services.ai_service import AIService
from ..services.logging_service import LogLevel

logger = logging.getLogger(__name__)

# Global AI service instance
_ai_service_instance: AIService | None = None


async def init_ai_service(embed_logger=None) -> AIService:
    """
    Initialize the singleton AIService if not already initialized,
    and return the live instance.
    """
    global _ai_service_instance
    if _ai_service_instance is None:
        svc = AIService()
        await svc.setup(embed_logger)
        _ai_service_instance = svc
        if embed_logger:
            await embed_logger.log_custom(
                service="AI Helper",
                title="AI Service Initialized",
                description="AI helper functions are now available",
                level=LogLevel.SUCCESS,
                fields={
                    "Service": "AI Helper",
                    "Provider": svc.provider_snapshot()["configured_provider"],
                    "Status": "✅ Ready",
                },
            )
    return _ai_service_instance


def get_ai_service() -> AIService | None:
    """Return the live AIService instance (if initialized)."""
    global _ai_service_instance
    return _ai_service_instance


def get_ai_model_registry() -> dict[str, dict[str, Any]]:
    """
    Expose the model registry to cogs for autocomplete and display.
    Returns an empty dict if the service is not ready yet.
    """
    svc = get_ai_service()
    return svc.get_model_registry() if svc else {}


def set_ai_default_model(model_key: str) -> str:
    """
    Set the default model key (friendly key from registry) OR a raw API name.
    Returns the value now stored as default.
    """
    svc = get_ai_service()
    if not svc:
        return model_key
    # A registry key is stored as-is; any other value is kept raw as an escape hatch.
    svc.default_model = model_key
    svc._model_override = None if model_key == "auto" else model_key
    return svc.default_model


def get_ai_config() -> dict[str, Any]:
    """
    Small snapshot of AI configuration for admin display.
    """
    svc = get_ai_service()
    if not svc:
        return {"service_status": "inactive"}

    reg = svc.get_model_registry()
    current_key = svc._model_override or (
        svc.config.anthropic_sonnet_model if svc.anthropic_api_key else svc.default_model
    )
    info = reg.get(
        current_key,
        {
            "display": current_key,
            "api_name": svc.resolve_model_name(current_key),
            "ctx": None,
            "tps": None,
            "in_price": None,
            "out_price": None,
        },
    )
    return {
        **svc.provider_snapshot(),
        "service_status": "active" if svc.groq_api_key or svc.anthropic_api_key else "inactive",
        "default_model_key": current_key,
        "default_model_display": info.get("display", current_key),
        "default_model_api": info.get("api_name", svc.resolve_model_name(current_key)),
        "rate_limit_rpm": svc.requests_per_minute,
        "base_url": "https://api.anthropic.com/v1" if svc.anthropic_api_key else svc.groq_base_url,
        "anthropic_models_validated": sorted(svc.supported_anthropic_models),
        "groq_models_validated": sorted(svc.supported_api_models),
        "available_models": [
            {
                "key": k,
                "display": v["display"],
                "api_name": v["api_name"],
                "ctx": v.get("ctx"),
                "tps": v.get("tps"),
                "in_price": v.get("in_price"),
                "out_price": v.get("out_price"),
            }
            for k, v in reg.items()
        ],
    }


# Convenience functions for common AI operations


async def ask_ai(
    prompt: str,
    system_context: str | None = None,
    max_length: int = 500,
    creativity: float = 0.7,
    *,
    purpose: str = "chat",
    user_id: str | None = None,
    authorized_complex: bool = False,
    admin_override: bool = False,
) -> str:
    """
    Quick AI prompt - most common use case

    Args:
        prompt: What to ask the AI
        system_context: Context/instructions for AI
        max_length: Maximum response length
        creativity: 0 (focused) to 1 (creative)

    Returns:
        AI response as string
    """
    service = get_ai_service()
    if not service:
        logger.error("AI service not initialized for ask_ai request")
        raise Exception("AI service not initialized")

    try:
        result = await service.quick_prompt(
            prompt=prompt,
            system_prompt=system_context,
            max_tokens=max_length,
            temperature=creativity,
            purpose=purpose,
            user_id=user_id,
            authorized_complex=authorized_complex,
            admin_override=admin_override,
        )

        # NOTE: success is no longer logged here. Per-request AI activity is
        # aggregated centrally in AIService.generate_response (bump + periodic
        # flush_summary) to avoid a per-call embed. Errors are still logged.
        return result
    except Exception as e:
        logger.error(f"ask_ai failed: {e}")
        if service.embed_logger:
            await service.embed_logger.log_error(
                service="AI Helper", error=e, context=f"ask_ai failed - prompt: {prompt[:50]}..."
            )
        raise


async def moderate_message(content: str) -> dict[str, Any]:
    """
    Check if message content is appropriate

    Args:
        content: Message content to check

    Returns:
        Dict with moderation results:
        {
            "is_appropriate": bool,
            "violations": list,
            "severity": str,
            "reason": str
        }
    """
    service = get_ai_service()
    if not service:
        logger.warning("AI service not available for moderation")
        # Return safe default if service unavailable (never punish on uncertainty)
        return {
            "is_appropriate": True,
            "categories": [],
            "violations": [],
            "severity": "low",
            "confidence": 0.0,
            "reason": "AI service unavailable",
            "language": "unknown",
        }

    try:
        # Moderation is logged at a SINGLE place: AIService.moderate_content
        # emits the "Content Flagged" embed, and the moderation pipeline
        # (smart_moderation_service) logs the actual action taken. This helper
        # no longer logs a duplicate "Content Moderation Alert".
        return await service.moderate_content(content)
    except Exception as e:
        logger.error(f"moderate_message failed: {e}")
        if service and service.embed_logger:
            await service.embed_logger.log_error(
                service="AI Helper",
                error=e,
                context=f"moderate_message failed - content length: {len(content)}",
            )
        # Return safe default on error
        return {
            "is_appropriate": True,
            "violations": [],
            "severity": "low",
            "reason": f"Moderation failed: {e}",
        }


async def translate_message(
    text: str, to_language: str = "english", *, user_id: str | None = None
) -> str:
    """
    Translate text to specified language

    Args:
        text: Text to translate
        to_language: Target language

    Returns:
        Translated text
    """
    service = get_ai_service()
    if not service:
        logger.error("AI service not available for translation")
        return text  # Return original if service unavailable

    try:
        result = await service.translate_text(
            text, to_language, **({"user_id": user_id} if user_id else {})
        )

        # Log translation request
        if service.embed_logger:
            await service.embed_logger.log_custom(
                service="AI Helper",
                title="Translation Completed",
                description="AI helper translated text successfully",
                level=LogLevel.SUCCESS,
                fields={
                    "Function": "translate_message",
                    "Original Length": f"{len(text)} chars",
                    "Translated Length": f"{len(result)} chars",
                    "Target Language": to_language,
                    "Status": "✅ Success",
                },
            )

        return result
    except Exception as e:
        logger.error(f"translate_message failed: {e}")
        if service.embed_logger:
            await service.embed_logger.log_error(
                service="AI Helper",
                error=e,
                context=f"translate_message failed - to {to_language}, length: {len(text)}",
            )
        return text  # Return original on error


async def explain_concept(
    text: str, context: str = "Discord server", *, user_id: str | None = None
) -> str:
    """
    Get AI explanation of a concept

    Args:
        text: Text/concept to explain
        context: Context for explanation

    Returns:
        AI explanation
    """
    service = get_ai_service()
    if not service:
        logger.error("AI service not available for explanation")
        return "AI explanation service unavailable"

    try:
        result = await service.explain_text(
            text, context, **({"user_id": user_id} if user_id else {})
        )

        # Log explanation request
        if service.embed_logger:
            await service.embed_logger.log_custom(
                service="AI Helper",
                title="Concept Explained",
                description="AI helper generated explanation",
                level=LogLevel.SUCCESS,
                fields={
                    "Function": "explain_concept",
                    "Concept": text[:50] + ("..." if len(text) > 50 else ""),
                    "Context": context,
                    "Explanation Length": f"{len(result)} chars",
                    "Status": "✅ Success",
                },
            )

        return result
    except Exception as e:
        logger.error(f"explain_concept failed: {e}")
        if service.embed_logger:
            await service.embed_logger.log_error(
                service="AI Helper",
                error=e,
                context=f"explain_concept failed - concept: {text[:50]}..., context: {context}",
            )
        # Re-raise so the caller's exception handling (e.g. /ai explain) sends
        # an ephemeral error instead of posting "Explanation failed: ..." publicly.
        raise


async def smart_reply(
    user_message: str,
    conversation_context: list[str] | None = None,
    bot_personality: str = "helpful Discord bot",
    *,
    user_id: str | None = None,
) -> str:
    """
    Generate contextual reply to user message

    Args:
        user_message: User's message
        conversation_context: Previous messages for context
        bot_personality: How the bot should respond

    Returns:
        AI-generated reply
    """
    service = get_ai_service()
    if not service:
        logger.error("AI service not available for smart reply")
        return "Teď nemůžu přemýšlet, zkus to prosím za chvíli!"

    try:
        # Route through the unified VSB-grade prompt (Czech default, language
        # detection, anti-hallucination guidance) instead of a generic English
        # 'helpful bot' prompt. Stateless: no per-user memory writes here.
        result = await service.quick_vsb_reply(
            user_message=user_message,
            conversation_context=conversation_context,
            temperature=0.6,
            user_id=user_id,
        )

        # Log smart reply request
        if service.embed_logger:
            await service.embed_logger.log_custom(
                service="AI Helper",
                title="Smart Reply Generated",
                description="AI helper created contextual response",
                level=LogLevel.SUCCESS,
                fields={
                    "Function": "smart_reply",
                    "User Message Length": f"{len(user_message)} chars",
                    "Context Messages": str(len(conversation_context or [])),
                    "Bot Personality": bot_personality,
                    "Reply Length": f"{len(result)} chars",
                    "Status": "✅ Success",
                },
            )

        return result
    except Exception as e:
        logger.error(f"smart_reply failed: {e}")
        if service.embed_logger:
            await service.embed_logger.log_error(
                service="AI Helper",
                error=e,
                context=f"smart_reply failed - message: {user_message[:50]}..., personality: {bot_personality}",
            )
        return "Teď se mi nedaří vygenerovat odpověď, zkus to prosím za chvíli!"


async def improve_text(
    text: str,
    instruction: str = "make it clearer and more professional",
    *,
    user_id: str | None = None,
) -> str:
    """
    Improve text based on instructions

    Args:
        text: Original text
        instruction: How to improve it

    Returns:
        Improved text
    """
    service = get_ai_service()
    if not service:
        logger.error("AI service not available for text improvement")
        return text

    # Single line and capped: the instruction is spliced into the system prompt.
    instruction = " ".join(str(instruction or "").split())[:200]
    system_prompt = f"Improve the given text by: {instruction}. Only return the improved version."

    try:
        result = await service.quick_prompt(
            prompt=text,
            system_prompt=system_prompt,
            max_tokens=min(len(text) * 2, 1500),  # capped: pasted walls of text can't blow tokens
            temperature=0.5,
            purpose="improvement",
            user_id=user_id,
        )

        # Log text improvement
        if service.embed_logger:
            await service.embed_logger.log_custom(
                service="AI Helper",
                title="Text Improved",
                description="AI helper improved text quality",
                level=LogLevel.SUCCESS,
                fields={
                    "Function": "improve_text",
                    "Original Length": f"{len(text)} chars",
                    "Improved Length": f"{len(result)} chars",
                    "Instruction": instruction,
                    "Improvement Ratio": (
                        f"{len(result)/len(text):.2f}x" if len(text) > 0 else "N/A"
                    ),
                    "Status": "✅ Success",
                },
            )

        return result
    except Exception as e:
        logger.error(f"improve_text failed: {e}")
        if service.embed_logger:
            await service.embed_logger.log_error(
                service="AI Helper",
                error=e,
                context=f"improve_text failed - instruction: {instruction}, text length: {len(text)}",
            )
        return text
