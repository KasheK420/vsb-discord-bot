"""DEV diag (run INSIDE the bot container): inspect log-thread reality.

Checks whether the seeded old thread ids still exist and lists the threads that
actually live under the admin log channel (active + archived). Uses the bot
token already present in the container env (never printed).
"""

import asyncio
import os

import aiohttp

ADMIN_CH = "691419856632938556"
GUILD = os.getenv("DISCORD_GUILD_ID", "631124326522945546")
OLD = {
    "COMMAND": "1510954757622333521",
    "WEB": "1510954756380557362",
    "USER": "1510954755265003600",
    "DATABASE": "1510954722989838419",
    "ERROR": "1510954720846417942",
    "SECURITY": "1510954720058151024",
    "MEMBER": "1510954718812438629",
    "AI": "1510954716283011115",
    "MODERATION": "1510954714794164237",
    "AUTH": "1510954713464574093",
    "STARTUP": "1510954712512598116",
    "SYSTEM": "1510954722167754772",
}


async def main():
    token = os.getenv("DISCORD_BOT_TOKEN") or os.getenv("DISCORD_TOKEN")
    if not token:
        print("NO TOKEN IN ENV")
        return
    h = {"Authorization": f"Bot {token}"}
    async with aiohttp.ClientSession(headers=h) as s:
        print("=== fetch each seeded OLD thread id ===")
        for cat, tid in OLD.items():
            async with s.get(f"https://discord.com/api/v10/channels/{tid}") as r:
                if r.status == 200:
                    j = await r.json()
                    meta = j.get("thread_metadata", {})
                    print(
                        f"{cat:10} {tid} -> 200 name={j.get('name')!r} "
                        f"parent={j.get('parent_id')} archived={meta.get('archived')} "
                        f"locked={meta.get('locked')}"
                    )
                else:
                    print(f"{cat:10} {tid} -> {r.status} {(await r.text())[:60]}")
        print("=== ACTIVE threads under admin channel ===")
        async with s.get(f"https://discord.com/api/v10/guilds/{GUILD}/threads/active") as r:
            d = await r.json()
            for t in d.get("threads", []):
                if str(t.get("parent_id")) == ADMIN_CH:
                    print(f"  active {t['id']} name={t['name']!r}")
        print("=== ARCHIVED public threads under admin channel ===")
        async with s.get(
            f"https://discord.com/api/v10/channels/{ADMIN_CH}/threads/archived/public?limit=100"
        ) as r:
            if r.status == 200:
                d = await r.json()
                for t in d.get("threads", []):
                    print(f"  archived {t['id']} name={t['name']!r}")
            else:
                print(f"  archived list -> {r.status} {(await r.text())[:80]}")


asyncio.run(main())
