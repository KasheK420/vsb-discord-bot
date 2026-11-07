# bot/utils/mention_guard.py
#
# Makes sure the bot never mentions anyone who does not deserve it, and above
# all never pings @everyone or a role.
#
# Why this exists
# ---------------
# On 2026-08-03 people on the server managed to convince the AI to replace nouns
# in its replies with the text `<@336163891417710604>`. The bot obediently started
# writing other users' mentions. This kind of prompt injection cannot be reliably
# stopped by telling the model "don't do that": the model's job is to obey, and
# the attacker writes instructions in the same channel as the operator. Only a
# layer *below* the model is reliable: whatever goes out passes through here.
#
# Two independent safeguards
# --------------------------
# 1. ``SAFE_MENTIONS`` as the default for the whole bot. Discord then refuses to
#    ping @everyone/@here/roles on its side, whatever the text contains.
# 2. ``neutralize_mentions`` on AI text. This also covers what the first layer
#    cannot: a mention without a ping is still **rendered** as a blue link to the
#    person, so it looks like the bot is talking about them. That alone is
#    abusable (harassment, pretending the bot accused someone) and hard to trace
#    in the log.
#
# Why both, when the second is enough
# -----------------------------------
# The first layer also protects code that does not exist yet and does not rely
# on anyone remembering it. The second prevents rendering, but only applies where
# someone calls it. Neither is sufficient on its own.
from __future__ import annotations

import re

import discord

#: Default allowed mentions for the whole bot.
#:
#: **Beware of a discord.py trap:** ``AllowedMentions(users=True)`` does NOT mean
#: "users only". Unset fields hold a sentinel that translates to allowed, so
#: that call alone produces ``parse: [everyone, users, roles]``. Only this
#: default saves the day: discord.py merges the two and unset fields fall back
#: to it. So only change this value knowing that it also applies to calls that
#: think they are safe.
SAFE_MENTIONS = discord.AllowedMentions(
    everyone=False,  # @everyone and @here: the bot never pings them
    roles=False,  # roles are pinged only where explicitly allowed
    users=True,  # user mentions stay (contest winners, notifications)
    replied_user=True,
)

#: Role mention. Must be tried before the user one; they differ only by `&`.
_ROLE_RE = re.compile(r"<@&(\d+)>")

#: User mention; `<@!id>` is the older form for a member with a server nickname.
_USER_RE = re.compile(r"<@!?(\d+)>")

#: Channel mentions are left alone: a channel cannot be "pinged" and the link is useful.

#: Mass mentions. Separate, because they have no angle brackets.
_MASS_RE = re.compile(r"@(everyone|here)\b", re.IGNORECASE)

#: Zero-width space. Breaks the token so Discord does not recognize it, while a
#: human reads the text unchanged.
_ZWSP = "​"


def neutralize_mentions(text: str) -> str:
    """Strip the text of everything that could mention someone.

    Intended for **model output**, not for content from people: anything the AI
    generates is sent through this.

    Mentions are replaced with a readable description, not just a broken token.
    If `<@123>` were left with an inserted zero-width space, the reader would see
    a raw ID and not know what to make of it; `@uživatel` says what happened and
    cannot be clicked.

    ``@everyone`` and ``@here``, on the other hand, are only broken, because
    those words make sense in an ordinary sentence and rewriting them would
    change the meaning.
    """
    if not text:
        return text
    out = _ROLE_RE.sub("@role", text)
    out = _USER_RE.sub("@uživatel", out)
    return _MASS_RE.sub(lambda m: f"@{_ZWSP}{m.group(1)}", out)


def contains_mention(text: str) -> bool:
    """Does the text contain anything that could mention someone? For logging and tests."""
    if not text:
        return False
    return bool(_ROLE_RE.search(text) or _USER_RE.search(text) or _MASS_RE.search(text))
