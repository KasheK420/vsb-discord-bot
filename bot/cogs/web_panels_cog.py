# bot/cogs/web_panels_cog.py
#
# Consumer of `panel_publish_queue` — the web's MEE6-style embed / role-panel
# editor publishes through this cog (contract docs/2026-07-28-db-kontrakt-web.md
# §5). The web never talks to Discord; it writes a row and the bot does the rest.
#
# Why a separate cog from vsb_panels_cog
# --------------------------------------
# vsb_panels_cog owns the SIX standing panels that are declared in code: their
# definition is a constant, the deploy is the edit, and there is no DB row
# anywhere. These panels are the opposite — an admin builds them at runtime in a
# browser. Mixing the two would put the hand-verified faculty panels at the
# mercy of whatever the editor produced.
#
# What IS reused, deliberately:
#   * the persistent-view pattern — custom_id ``vsb:web:<panel_id>:<key>``
#     carries no message id, so the view survives a restart, a re-publish and a
#     message edit. Four segments, so it can never collide with the standing
#     panels' three-segment ``vsb:<panel>:<row>`` ids;
#   * ``_apply_role_diff`` — the exact same add/remove path, including the
#     "role is above the bot" guard and the ephemeral confirmation;
#   * ``compute_toggle_diff`` semantics via that helper, so a select behaves
#     identically to the faculty picker.
#
# Failure policy: a bad payload is DATA, not an exception. It becomes
# ``status='failed'`` with a Czech reason the editor can display. The loop never
# dies and a row is never retried forever.
from __future__ import annotations

import asyncio
import logging
from typing import Any

import discord
from discord import Interaction
from discord.ext import commands

from bot.cogs.vsb_panels_cog import _apply_role_diff
from bot.database.database_service import database_service
from bot.database.queries.panel_publish_queries import PanelPublishQueries
from bot.utils.nudge import wait_for_nudge
from bot.utils.panel_payload import describe_errors, validate_payload
from bot.utils.variables import build_context, render_spec, spec_role_ids

logger = logging.getLogger(__name__)

LOOP_INTERVAL_S = 10.0
BATCH_LIMIT = 10

_BUTTON_STYLES = {
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
}


# --------------------------------------------------------------------------- #
# Components
# --------------------------------------------------------------------------- #


class _WebSelect(discord.ui.Select):
    """Role dropdown built from a validated payload row."""

    def __init__(self, row: dict[str, Any], row_index: int):
        self._role_ids = [int(o["role_id"]) for o in row["options"]]
        super().__init__(
            placeholder=row.get("placeholder") or None,
            min_values=int(row["min_values"]),
            max_values=int(row["max_values"]),
            custom_id=row["custom_id"],
            row=row_index,
            options=[
                discord.SelectOption(
                    label=str(o["label"])[:100],
                    value=str(o["role_id"]),
                    description=(o.get("description") or None),
                    emoji=(o.get("emoji") or None),
                    default=bool(o.get("default")),
                )
                for o in row["options"]
            ],
        )

    async def callback(self, interaction: Interaction):
        selected = {int(v) for v in self.values if v.isdigit()} & set(self._role_ids)
        await _apply_role_diff(interaction, list(self._role_ids), selected)


class _WebToggleButton(discord.ui.Button):
    """Single-role toggle built from a validated payload button."""

    def __init__(self, button: dict[str, Any], row_index: int):
        super().__init__(
            label=button.get("label") or None,
            emoji=(button.get("emoji") or None),
            style=_BUTTON_STYLES.get(
                button.get("style", "secondary"), discord.ButtonStyle.secondary
            ),
            custom_id=button["custom_id"],
            row=row_index,
        )
        self.role_id = int(button["role_id"])

    async def callback(self, interaction: Interaction):
        if not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message(
                "Tohle jde použít jen na serveru.", ephemeral=True
            )
        held = any(r.id == self.role_id for r in interaction.user.roles)
        selected = set() if held else {self.role_id}
        await _apply_role_diff(interaction, [self.role_id], selected)


class WebPanelView(discord.ui.View):
    """Persistent view for one web-authored panel (``timeout=None``)."""

    def __init__(self, spec: dict[str, Any]):
        super().__init__(timeout=None)
        self.panel_id = spec["panel_id"]
        for index, row in enumerate(spec.get("rows", [])):
            if row.get("type") == "select":
                self.add_item(_WebSelect(row, index))
                continue
            for button in row.get("buttons", []):
                if button.get("kind") == "link":
                    self.add_item(
                        discord.ui.Button(
                            label=button.get("label") or None,
                            emoji=(button.get("emoji") or None),
                            url=button["url"],
                            style=discord.ButtonStyle.link,
                            row=index,
                        )
                    )
                else:
                    self.add_item(_WebToggleButton(button, index))


def build_message_kwargs(spec: dict[str, Any]) -> dict[str, Any]:
    """
    Turn a validated spec into ``send``/``edit`` keyword arguments.

    ``view`` is always present (an empty View clears stale components on an
    edit, which is what "the admin removed the buttons" has to mean).
    """
    embed = discord.Embed.from_dict(spec["embed"]) if spec.get("embed") else None
    return {
        "content": spec.get("content") or None,
        "embed": embed,
        "view": WebPanelView(spec),
    }


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #


class WebPanelsCog(commands.Cog):
    """Polls ``panel_publish_queue`` every ~10 s and carries requests out."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._task: asyncio.Task | None = None
        self.processed = 0
        self.failed = 0
        self.restored = 0

    # ---------------- lifecycle ----------------

    async def cog_load(self):
        try:
            await PanelPublishQueries.ensure_schema(database_service.pool)
        except Exception as e:
            logger.error("[WebPanels] ensure_schema failed (non-fatal): %s", e)
        try:
            self.restored = await self.restore_views()
        except Exception as e:
            logger.error("[WebPanels] restoring persistent views failed: %s", e)
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="web-panels-queue")

    async def cog_unload(self):
        if self._task:
            self._task.cancel()
            self._task = None

    async def _loop(self) -> None:
        """Never dies: every iteration is wrapped, cancellation propagates."""
        while True:
            try:
                # Sleeps the full interval unless the web nudges us first — the
                # nudge only shortens the wait, so losing it costs 10 s, never
                # a publish.
                await wait_for_nudge("panels", LOOP_INTERVAL_S)
                await self.process_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[WebPanels] queue loop iteration failed (ignored): %s", e)

    # ---------------- persistence ----------------

    async def restore_views(self) -> int:
        """
        Re-register a persistent view for every still-live published panel.

        Without this the buttons of a web-authored panel stop responding after a
        restart — the message keeps rendering them, which is exactly the failure
        mode the old Vratny bot left behind.
        """
        rows = await PanelPublishQueries.load_live_panels(database_service.pool)
        restored = 0
        for row in rows:
            spec, errors = validate_payload(row.get("payload"))
            if spec is None:
                logger.warning(
                    "[WebPanels] live panel %s has an invalid payload, view not restored: %s",
                    row.get("result_message_id"),
                    describe_errors(errors, limit=3),
                )
                continue
            if not spec["rows"]:
                continue  # nothing interactive to restore
            try:
                self.bot.add_view(WebPanelView(spec))
                restored += 1
            except Exception as e:
                logger.warning("[WebPanels] add_view for panel %r failed: %s", spec["panel_id"], e)
        if restored:
            logger.info("[WebPanels] %d persistentních view obnoveno z DB", restored)
        return restored

    # ---------------- queue processing ----------------

    async def process_once(self, *, limit: int = BATCH_LIMIT) -> int:
        """Handle one batch of pending requests. Returns how many were closed."""
        pool = database_service.pool
        if pool is None:
            return 0
        rows = await PanelPublishQueries.fetch_pending(pool, limit=limit)
        handled = 0
        for row in rows:
            row_id = int(row["id"])
            try:
                result_id, error = await self.handle_row(row)
            except Exception as e:  # pragma: no cover - defensive
                result_id, error = None, f"{type(e).__name__}: {e}"
                logger.warning("[WebPanels] row %s raised: %s", row_id, error)
            try:
                if error:
                    self.failed += 1
                    await PanelPublishQueries.mark_failed(pool, row_id, error)
                else:
                    self.processed += 1
                    await PanelPublishQueries.mark_done(pool, row_id, result_message_id=result_id)
            except Exception as e:
                # Could not close the row out — leave it pending, the next pass
                # retries. Bounded: only reachable while the DB is broken.
                logger.warning("[WebPanels] cannot close row %s: %s", row_id, e)
                continue
            handled += 1
        return handled

    async def handle_row(self, row: dict[str, Any]) -> tuple[int | None, str | None]:
        """
        Carry out one request.

        Returns ``(result_message_id, error)`` — exactly one of them is set.
        Never raises for anything the web can cause; only genuinely unexpected
        errors bubble up to :meth:`process_once`.
        """
        action = str(row.get("action") or "publish").lower()
        message_id = row.get("message_id")
        channel_id = row.get("channel_id")

        channel, error = await self._resolve_channel(channel_id)
        if error:
            return None, error

        if action == "unpublish":
            if not message_id:
                return None, "unpublish vyžaduje message_id"
            return await self._delete_message(channel, int(message_id))

        spec, errors = validate_payload(row.get("payload"))
        if spec is None:
            return None, describe_errors(errors)

        if action == "update" and not message_id:
            return None, "update vyžaduje message_id (bez něj použij action 'publish')"

        # Variables (§6). A panel is a broadcast message with no recipient, so
        # only server values are substituted into the shared text; `{user}`
        # stays literal and it is obvious at a glance that it does not belong
        # in a panel. `{role}`, on the other hand, DOES have a context, but only
        # for components: each button and option knows the role it grants, so
        # exactly that role is substituted into its label. Substitution happens
        # only AFTER validation, so Discord limits are counted from the server
        # name, not from "{server}".
        guild = getattr(channel, "guild", None)
        spec = render_spec(
            spec,
            build_context(
                server=getattr(guild, "name", None),
                member_count=getattr(guild, "member_count", None),
            ),
            role_names=self._role_names(guild, spec),
        )

        try:
            kwargs = build_message_kwargs(spec)
        except Exception as e:
            # Discord-side construction problems (a bogus emoji, a colour out of
            # range) land here instead of taking the loop down.
            return None, f"payload nelze sestavit: {type(e).__name__}: {e}"

        view = kwargs["view"]
        try:
            if message_id:
                message = await channel.fetch_message(int(message_id))
                await message.edit(**kwargs)
                result_id = message.id
            else:
                sent = await channel.send(**kwargs)
                result_id = sent.id
        except discord.NotFound:
            return None, f"zpráva {message_id} v kanálu {channel_id} neexistuje"
        except discord.Forbidden:
            return None, f"chybí oprávnění pro kanál {channel_id}"
        except discord.HTTPException as e:
            return None, f"Discord odmítl zprávu: {e.status} {e.text or e}"[:500]

        if spec["rows"]:
            try:
                self.bot.add_view(view)
            except Exception as e:
                # The message is already out there; a failed re-registration
                # only means the buttons would stop working after a restart.
                logger.warning("[WebPanels] add_view after publish failed: %s", e)
        return int(result_id), None

    def _role_names(self, guild: Any, spec: dict[str, Any]) -> dict[int, str]:
        """
        Names of the roles the panel references: the source for `{role}` (§6).

        A role the guild does not know (deleted between saving and publishing)
        does not get into the map, so `{role}` in that one label stays literal.
        Substituting an empty value would turn the button into a nameless
        rectangle and nobody would know a deleted role is behind it.
        """
        if guild is None:
            return {}
        out: dict[int, str] = {}
        for role_id in spec_role_ids(spec):
            try:
                role = guild.get_role(role_id)
            except Exception:  # pragma: no cover - defensive
                role = None
            if role is not None and getattr(role, "name", None):
                out[role_id] = str(role.name)
        return out

    async def _resolve_channel(self, channel_id: Any) -> tuple[Any, str | None]:
        try:
            channel_id = int(channel_id)
        except (TypeError, ValueError):
            return None, "channel_id není platné Discord ID"
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.NotFound:
                return None, f"kanál {channel_id} neexistuje"
            except discord.Forbidden:
                return None, f"chybí přístup ke kanálu {channel_id}"
            except discord.HTTPException as e:
                return None, f"kanál {channel_id} nedostupný: {e}"[:500]
        if not isinstance(channel, discord.abc.Messageable):
            return None, f"kanál {channel_id} není textový"
        return channel, None

    async def _delete_message(self, channel: Any, message_id: int) -> tuple[int | None, str | None]:
        try:
            message = await channel.fetch_message(message_id)
            await message.delete()
        except discord.NotFound:
            # Already gone — the desired end state, so this is a success.
            return message_id, None
        except discord.Forbidden:
            return None, f"chybí oprávnění smazat zprávu {message_id}"
        except discord.HTTPException as e:
            return None, f"zprávu {message_id} nelze smazat: {e}"[:500]
        return message_id, None

    def stats(self) -> dict[str, int]:
        return {
            "processed": self.processed,
            "failed": self.failed,
            "restored_views": self.restored,
        }


async def setup(bot: commands.Bot):
    await bot.add_cog(WebPanelsCog(bot))
