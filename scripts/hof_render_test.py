"""
scripts/hof_render_test.py — DEV-ONLY smoke test for the production HoF renderer.

Drives bot.services.message_render_service.render_message_card with a mock
discord.Message (no bot, no gateway) so we can eyeball the real production output
locally. On Windows it uses Segoe fonts via the loader's fallback; in Docker the
same code uses DejaVu + Noto Color Emoji.

Run:  python scripts/hof_render_test.py
Out:  ./_hof_previews/hof_PROD_golden.png
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.services.message_render_service import render_message_card  # noqa: E402


class _Avatar:
    # A real Discord default avatar so we exercise the round-avatar path.
    url = "https://cdn.discordapp.com/embed/avatars/3.png"


class _Author:
    display_name = "KasheK"
    display_avatar = _Avatar()


class _Channel:
    name = "general"


class _Reaction:
    def __init__(self, emoji, count):
        self.emoji = emoji
        self.count = count


class _Message:
    author = _Author()
    content = (
        "ngl tohle je úplně nejlepší hláška co tu kdy padla 😂 "
        "přihlašte mě do síně slávy hned teď ⭐🔥"
    )
    reactions = [_Reaction("⭐", 23), _Reaction("😂", 15), _Reaction("🔥", 8)]
    created_at = datetime(2026, 6, 7, 14, 32, tzinfo=timezone.utc)
    channel = _Channel()


async def main():
    out = Path(__file__).resolve().parent.parent / "_hof_previews"
    out.mkdir(exist_ok=True)
    data = await render_message_card(_Message(), stars=23)
    p = out / "hof_PROD_golden.png"
    p.write_bytes(data)
    print(f"wrote {p} ({len(data)} bytes)")


if __name__ == "__main__":
    asyncio.run(main())
