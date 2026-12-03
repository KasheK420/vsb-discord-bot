"""
bot/services/bot_config_service.py

Runtime configuration overlay (contract section 3,
docs/database-contract.md).

Model:

    moderation.json  ->  DEFAULTS  (the only source of truth for which keys
                                    exist at all — the whitelist)
    bot_config       ->  OVERLAY   (what an admin tool changed; unknown keys ignored)
    DEFAULTS + OVERLAY -> EFFECTIVE (what the bot actually runs)

The effective state is mirrored back into ``bot_config`` under ``effective.*``
plus ``effective._meta``, so admin tools can always see what the bot is really using
even when an overlay key was rejected. Every 60 s the service compares
``max(updated_at)`` over the NON-effective rows; a change triggers a reload and
re-apply without restarting the bot.

Safety: a database outage is a no-op — the bot keeps running with the last
effective configuration (falling back to the pure moderation.json defaults if
the very first load failed). Applying a configuration is wrapped so a bad
overlay can never kill the poll loop.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ..database.queries.bot_config_queries import EFFECTIVE_PREFIX, BotConfigQueries
from ..utils.nudge import wait_for_nudge

logger = logging.getLogger(__name__)

RELOAD_INTERVAL_S = 60.0


# --------------------------------------------------------------------------- #
# Pure helpers (no DB / Discord) — unit-testable.
# --------------------------------------------------------------------------- #


def deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """
    Recursively merge ``overlay`` onto a COPY of ``base``.

    Nested dicts are merged key-by-key so the web can change a single nested
    setting (e.g. ``limits.daily_ai_limit``) without having to resend — and
    accidentally truncate — the whole sub-object. Lists and scalars replace
    wholesale, which is what an editor expects for e.g. ``whitelisted_channels``.
    """
    out = copy.deepcopy(base)
    for key, value in (overlay or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def filter_overlay(
    overlay: dict[str, Any], defaults: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """
    Keep only overlay keys the bot actually knows.

    Rejected: anything with the reserved ``effective.`` prefix (bot-owned
    mirror) and any key absent from ``defaults`` (the whitelist per the
    contract). Returns ``(accepted, rejected_keys)``.
    """
    accepted: dict[str, Any] = {}
    rejected: list[str] = []
    for key, value in (overlay or {}).items():
        if not isinstance(key, str) or key.startswith(EFFECTIVE_PREFIX):
            rejected.append(str(key))
            continue
        if key not in defaults:
            rejected.append(key)
            continue
        accepted[key] = value
    return accepted, rejected


def build_effective(
    defaults: dict[str, Any], overlay: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """defaults + whitelisted overlay -> (effective config, rejected keys)."""
    accepted, rejected = filter_overlay(overlay, defaults)
    return deep_merge(defaults, accepted), rejected


# --------------------------------------------------------------------------- #
# Service
# --------------------------------------------------------------------------- #


class BotConfigService:
    """Loads the overlay, applies it, mirrors the result, polls for changes."""

    def __init__(
        self,
        pool_provider: Callable[[], Any],
        defaults: dict[str, Any],
        *,
        apply_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._pool_provider = pool_provider
        # Pristine snapshot — never mutated, so a bad overlay can always be
        # rolled back by simply deleting the row on the web side.
        self.defaults: dict[str, Any] = copy.deepcopy(defaults or {})
        # Extra default sections contributed by cogs (e.g. ``economy``). Kept
        # separately so a moderation.json reload cannot silently drop them.
        self._extra_defaults: dict[str, Any] = {}
        self.effective: dict[str, Any] = copy.deepcopy(self.defaults)
        self._apply_callback = apply_callback
        self._task: asyncio.Task | None = None
        self._last_version: datetime | None = None
        self.last_loaded_at: datetime | None = None
        self.last_rejected: list[str] = []
        self.last_error: str | None = None
        self.reloads = 0

    # ----------------------------------------------------------------- #
    # Defaults ownership
    # ----------------------------------------------------------------- #

    def register_defaults(self, section: str, values: dict[str, Any]) -> None:
        """
        Let a cog contribute its own top-level defaults section.

        ``moderation.json`` is the whitelist for everything moderation-shaped,
        but features that live elsewhere (the XP economy) still want the same
        web-editable overlay. Registering here does three things at once: the
        key becomes whitelisted (:func:`filter_overlay` accepts it), it lands in
        ``effective.*`` so the web can see what the bot really runs, and it
        survives a ``/modreload`` because it is remembered separately.

        Does NOT reload by itself — the caller decides when (usually
        ``await service.reload(force=True)`` right after registering).
        """
        if not isinstance(section, str) or not section or section.startswith(EFFECTIVE_PREFIX):
            raise ValueError(f"invalid defaults section: {section!r}")
        snapshot = copy.deepcopy(values or {})
        self._extra_defaults[section] = snapshot
        self.defaults[section] = copy.deepcopy(snapshot)
        # Keep the currently-effective view usable even before the next reload.
        self.effective.setdefault(section, copy.deepcopy(snapshot))

    def set_base_defaults(self, base: dict[str, Any]) -> None:
        """
        Replace the moderation.json-derived defaults, keeping registered extras.

        Used by ``/modreload``: assigning ``service.defaults`` directly would
        throw away every section a cog registered.
        """
        self.defaults = copy.deepcopy(base or {})
        for section, values in self._extra_defaults.items():
            self.defaults[section] = copy.deepcopy(values)

    def section(self, name: str) -> dict[str, Any]:
        """Effective sub-config for ``name`` ({} when absent or not a dict)."""
        value = self.effective.get(name)
        return value if isinstance(value, dict) else {}

    async def patch_section(
        self, name: str, patch: dict[str, Any], *, updated_by: str = "bot"
    ) -> bool:
        """
        Deep-merge ``patch`` into the OVERLAY row for ``name`` and reload.

        Why the bot writes the overlay at all: some settings have a slash
        command as well as a web form (``/autorole``). Two writers, one row —
        so the command must land in the same place the web edits and the bot
        reads, otherwise the setting has two truths again, which is the very
        thing this method exists to stop.

        The read-modify-write is deliberate. Writing only ``patch`` would drop
        every sibling key the web set, and writing the whole EFFECTIVE section
        would freeze today's defaults into the overlay, so a later default
        change would silently not apply.

        Returns True when the write went through. Never raises: a DB outage
        must not take down a slash command, let alone the bot.
        """
        if not isinstance(name, str) or not name or name.startswith(EFFECTIVE_PREFIX):
            return False
        if not isinstance(patch, dict) or not patch:
            return False
        pool = self._pool_provider()
        try:
            overlay = await BotConfigQueries.get_overlay(pool)
            current = overlay.get(name)
            merged = deep_merge(current if isinstance(current, dict) else {}, patch)
            await BotConfigQueries.upsert(pool, name, merged, updated_by=updated_by)
        except Exception as e:
            self.last_error = str(e)[:200]
            logger.warning("[BotConfig] patch of section %r failed: %s", name, e)
            return False
        # Force, because our own write bumps max(updated_at) but the caller
        # wants the new value visible NOW, not on the next 60 s poll.
        await self.reload(force=True)
        return True

    async def setup(self) -> None:
        """Ensure the table, do the first load, then start the 60 s poll loop."""
        try:
            await BotConfigQueries.ensure_schema(self._pool_provider())
        except Exception as e:
            logger.warning("[BotConfig] ensure_schema failed (running on defaults): %s", e)
        await self.reload(force=True)
        if self._task is None:
            self._task = asyncio.create_task(self._poll_loop(), name="bot-config-poll")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None

    async def _poll_loop(self) -> None:
        while True:
            try:
                # A nudge from the web shortens the 60 s wait and forces the
                # reload, so an admin who just saved a setting does not have to
                # wonder whether it took. Without it nothing changes: the poll
                # still notices the new max(updated_at) on its own schedule.
                nudged = await wait_for_nudge("config", RELOAD_INTERVAL_S)
                await self.reload(force=nudged)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # pragma: no cover - defensive
                self.last_error = str(e)[:200]
                logger.warning("[BotConfig] poll loop error (ignored): %s", e)

    async def reload(self, *, force: bool = False) -> bool:
        """
        Reload the overlay when it changed (or when ``force``). Returns True when
        a new effective configuration was applied.

        Never raises: a DB failure leaves the current effective config in place.
        """
        pool = self._pool_provider()
        try:
            version = await BotConfigQueries.overlay_version(pool)
            if not force and version == self._last_version:
                return False
            overlay = await BotConfigQueries.get_overlay(pool)
        except Exception as e:
            self.last_error = str(e)[:200]
            logger.warning("[BotConfig] overlay read failed (keeping current config): %s", e)
            return False

        effective, rejected = build_effective(self.defaults, overlay)
        self.effective = effective
        self.last_rejected = rejected
        self._last_version = version
        self.last_loaded_at = datetime.now(UTC)
        self.reloads += 1
        self.last_error = None

        if rejected:
            logger.warning(
                "[BotConfig] ignoring %d unknown/reserved key(s) from web: %s",
                len(rejected),
                ", ".join(sorted(rejected)[:10]),
            )

        self._apply(effective)
        await self._mirror(effective)
        logger.info(
            "[BotConfig] effective config v%s applied (overlay keys: %d, rejected: %d)",
            effective.get("version", "?"),
            len(overlay) - len(rejected),
            len(rejected),
        )
        return True

    def _apply(self, effective: dict[str, Any]) -> None:
        """Hand the new config to the moderation service (never fatal)."""
        if self._apply_callback is None:
            return
        try:
            self._apply_callback(copy.deepcopy(effective))
        except Exception as e:
            logger.error("[BotConfig] apply callback failed (config not activated): %s", e)

    async def _mirror(self, effective: dict[str, Any]) -> None:
        """Write ``effective.*`` + ``effective._meta`` back. Best effort."""
        meta = {
            "version": effective.get("version", "unknown"),
            "loaded_at": (self.last_loaded_at or datetime.now(UTC)).isoformat(),
            "rejected_keys": sorted(self.last_rejected),
            "reloads": self.reloads,
        }
        try:
            await BotConfigQueries.write_effective(self._pool_provider(), effective, meta=meta)
        except Exception as e:
            self.last_error = str(e)[:200]
            logger.warning("[BotConfig] mirroring effective.* failed: %s", e)

    def stats(self) -> dict[str, Any]:
        return {
            "version": self.effective.get("version", "unknown"),
            "reloads": self.reloads,
            "loaded_at": self.last_loaded_at.isoformat() if self.last_loaded_at else None,
            "rejected_keys": list(self.last_rejected),
            "last_error": self.last_error,
        }


_config_service: BotConfigService | None = None


def set_config_service(service: BotConfigService | None) -> None:
    global _config_service
    _config_service = service


def get_config_service() -> BotConfigService | None:
    return _config_service
