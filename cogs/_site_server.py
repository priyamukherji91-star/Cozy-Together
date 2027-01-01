# cogs/_site_server.py
# -*- coding: utf-8 -*-
"""Channels, lines, settings and posts, as the admin panel shows and changes them.

Everything goes through the code the staff panel in Discord uses, so a change
made on the page and one made here can't mean two different things.
"""
from __future__ import annotations

import asyncio
import io
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional

import discord

from cogs import _site, _site_channels, moderation
from cogs._site import Oops, asker_of, number
from common import lines, permissions, settings

KINDS = {
    "clear", "line_add", "line_edit", "line_remove", "lines_reset", "status_ideas",
    "setting_save", "setting_reset", "switch_set", "post_again",
}
MOST_CLEARED = 200
CLEAR_LASTS = 15 * 60
MOST_PICTURES = 4
PICTURE_ID = re.compile(r"[0-9a-f-]{36}\.(?:png|jpg|gif)")

# What was last thought up for the status, until something else is.
_ideas: list[str] = []


# ── what the page shows ───────────────────────────────────────────────────────

def _no_clearing(channel: Any) -> str:
    may = channel.permissions_for(channel.guild.me)
    if may.manage_messages and may.read_message_history:
        return ""
    return "Mittens needs Discord's Manage Messages and Read Message History permissions in there."


def _text_channels(guild: Any) -> list[tuple[str, Any]]:
    return [
        (group.name if group else "No category", c) for group, channels in guild.by_category() for c in channels
        if isinstance(c, discord.TextChannel) and c.permissions_for(guild.me).view_channel
    ]


def postable(guild: Any) -> list[dict[str, str]]:
    """Where Mittens can post, in the order Discord lists them."""
    return [
        {"id": str(c.id), "name": c.name, "group": group}
        for group, c in _text_channels(guild) if c.permissions_for(guild.me).send_messages
    ]


def picture(bot: Any, guild: Any) -> dict[str, Any]:
    shut = _site_channels.locked()
    return {
        "channels": [
            {"id": str(c.id), "name": c.name, "group": group, "about": c.topic or "", "slow": c.slowmode_delay, "locked": str(c.id) in shut,
             "no": {**_site_channels.refused(c), **({"clear": why} if (why := _no_clearing(c)) else {})}}
            for group, c in _text_channels(guild)
        ],
        "settings": {
            "all": [
                {"key": s.key, "label": s.label, "about": s.about, "kind": "forum" if s.forum else "channel", "value": str(settings.channel_id(s.key) or 0),
                 "changed": settings.is_changed(s.key)}
                for s in settings.CHANNELS
            ],
            "roles": [],
            "forums": [{"id": str(c.id), "name": c.name} for c in guild.forums],
        },
        "switches": [
            {"key": s.key, "group": "What Mittens does", "label": s.label, "about": "", "on": settings.is_on(s.key), "until": 0}
            for s in settings.SWITCHES
        ],
        "status": {"now": getattr(bot.get_cog("StatusRotator"), "now", ""), "runs": bot.get_cog("StatusSuggester") is not None, "pool": "status", "ideas": _ideas},
        "pools": [
            {"key": p.key, "label": p.label, "where": p.where, "lines": lines.pool(p.key),
             "hint": p.hint().replace("`", "") if p.allowed else "", "changed": lines.is_overridden(p.key)}
            for p in lines.pools()
        ],
    }


# ── what is asked for ─────────────────────────────────────────────────────────

async def do(bot: Any, guild: Any, job: dict[str, Any]) -> str:
    kind = job["kind"]
    if kind == "clear":
        return await _clear(bot, guild, job)
    if kind.startswith("line"):
        try:
            return await asyncio.to_thread(_lines, job)
        except lines.LineError as exc:
            raise Oops(str(exc)) from None
    if kind in ("setting_save", "setting_reset", "switch_set"):
        # The same as the staff panel in Discord asks for.
        asker = asker_of(guild, job)
        if not (permissions.is_admin(asker) or permissions.is_owner(asker)):
            raise Oops("Changing how Mittens is set up needs Discord's Manage Server permission.")
    if kind.startswith("setting"):
        return await _setting(bot, guild, job)
    if kind == "switch_set":
        return _switch(job)
    if kind == "status_ideas":
        return await _think(bot, guild)
    if job.get("post") in ("pets", "doors"):
        from cogs import _site_setup  # noqa: PLC0415  (it needs this one)
        return await _site_setup.post_again(bot, guild, job)
    if job.get("post") != "tickets":
        raise Oops("I don't have that one.")
    return await _tickets(bot).post_button()


def _tickets(bot: Any) -> Any:
    cog = bot.get_cog("SupportTickets")
    if cog is None:
        raise Oops("The ticket part isn't running.")
    return cog


async def _clear(bot: Any, guild: Any, job: dict[str, Any]) -> str:
    """The last so many messages, as /purge does, and never one sent after the
    button was pressed. Pinned ones stay."""
    channel, asker = guild.get_channel(number(job.get("channel"))), asker_of(guild, job)
    want, asked = number(job.get("look")), number(job.get("before"))
    if not isinstance(channel, discord.TextChannel):
        raise Oops("That channel isn't there any more.")
    why = _no_clearing(channel)
    if why:
        raise Oops(why)
    mine = channel.permissions_for(asker)
    if not permissions.is_owner(asker) and not (mine.view_channel and mine.manage_messages and mine.read_message_history):
        raise Oops(f"You can't clear #{channel.name} yourself, so Mittens won't either.")
    if not 1 <= want <= MOST_CLEARED:
        raise Oops(f"Mittens can delete 1 to {MOST_CLEARED} at a time.")
    if job.get("who") or job.get("words"):
        raise Oops("Mittens can only delete the newest ones, whoever they're from.")
    if not time.time() - CLEAR_LASTS < asked < time.time() + 120:
        raise Oops("That was asked too long ago, so nothing was deleted. Press it again.")
    gone = await channel.purge(
        limit=want, before=datetime.fromtimestamp(asked + 1, timezone.utc), check=lambda m: not m.pinned,
        bulk=True, reason=moderation.audit_reason(asker),
    )
    logs = bot.get_cog("ModLogs")
    if logs is not None:
        await logs._send_log(guild, "Purge", fields=[
            ("Channel", channel.mention, True), ("Messages", str(len(gone)), True),
            ("By", f"{asker.mention} (`{asker.id}`), from the admin panel", True),
        ])
    return f"Deleted {len(gone)} message{'' if len(gone) == 1 else 's'} from #{channel.name}."


def _lines(job: dict[str, Any]) -> str:
    kind, key = job["kind"], str(job.get("pool", ""))
    pool = lines.get_pool(key)
    if pool is None:
        raise Oops("That list isn't there any more.")
    if kind == "lines_reset":
        lines.reset(key)
        return f"{pool.label} is back to the original lines."
    rows, text = lines.pool(key), str(job.get("text", "")).strip()
    if kind == "line_add":
        if text in rows:
            raise Oops("That line is already in there.")
        lines.save(key, [*rows, text])
        return "Line added."
    # Which one is said by its place and its words. If the two no longer agree
    # the list has changed since, and another line would be the one to go.
    n = number(job.get("n"))
    if not 0 <= n < len(rows) or rows[n].strip() != str(job.get("was", "")).strip():
        raise Oops("The list has changed since. Look again first.")
    if kind == "line_edit":
        lines.save(key, [*rows[:n], text, *rows[n + 1:]])
        return "Line saved."
    if len(rows) == 1:
        raise Oops("It needs at least one line.")
    lines.save(key, rows[:n] + rows[n + 1:])
    return "Line removed."


async def _setting(bot: Any, guild: Any, job: dict[str, Any]) -> str:
    setting = next((s for s in settings.CHANNELS if s.key == job.get("setting")), None)
    if setting is None:
        raise Oops("That setting isn't there any more.")
    value: Optional[int] = None
    if job["kind"] == "setting_save":
        value = number(job.get("value"))
        problem = settings.problem_with(setting, guild.get_channel(value))
        if problem:
            raise Oops(problem)
    if not settings.set_channel(setting.key, value):
        raise Oops("I couldn't save that, so nothing changed. Try again in a moment.")
    try:
        await settings_changed(bot, guild, setting.key)
    except (Oops, discord.HTTPException):
        raise Oops(f"{setting.label} is saved, but I couldn't post the button there.") from None
    return f"{setting.label} is saved." if value else f"{setting.label} is back to how it was."


async def settings_changed(bot: Any, guild: Any, key: str) -> None:
    """Puts right whatever is already posted and goes by that channel."""
    if key == "activity_pings" and (menus := bot.get_cog("WelcomeSetup")) is not None:
        await menus.refresh_role_menus(guild)       # the menu names the channel
    if key == "tickets" and _site.TOKEN:
        await _tickets(bot).post_button()


def _switch(job: dict[str, Any]) -> str:
    switch = next((s for s in settings.SWITCHES if s.key == job.get("switch")), None)
    if switch is None:
        raise Oops("That switch isn't there any more.")
    if job.get("until"):
        raise Oops("Mittens can't turn things back on by himself. Leave the time out.")
    on = job.get("on") == "1"
    if not settings.set_switch(switch.key, on):
        raise Oops("I couldn't save that, so nothing changed. Try again in a moment.")
    return f"{switch.label}: {'on' if on else 'off'}."


async def _think(bot: Any, guild: Any) -> str:
    global _ideas
    cog = bot.get_cog("StatusSuggester")
    if cog is None or cog.client is None:
        raise Oops("The part that thinks them up isn't running.")
    heard = await cog._collect_lines(guild)
    if not heard:
        raise Oops("There isn't enough chat to go on.")
    try:
        _ideas = await asyncio.wait_for(cog._generate_ideas(heard), 90)
    except asyncio.TimeoutError:
        raise Oops("That took too long. Try again.") from None
    if not _ideas:
        raise Oops("Nothing usable came back. Try again.")
    return f"{len(_ideas)} ideas."


def pinged(text: str) -> discord.AllowedMentions:
    """Exactly who the page said would be, and everybody only when it says so."""
    def found(pattern: str) -> list[discord.Object]:
        return [discord.Object(int(i)) for i in dict.fromkeys(re.findall(pattern, text))][:100]

    return discord.AllowedMentions(
        everyone=bool(re.search(r"@(?:everyone|here)\b", text)), replied_user=False,
        users=found(r"<@!?(\d{15,22})>"), roles=found(r"<@&(\d{15,22})>"),
    )


async def post(guild: Any, site: Any, job: dict[str, Any]) -> str:
    text, wanted = str(job.get("text", "")).strip(), str(job.get("channel", ""))
    pictures = [p for p in str(job.get("files", "")).split(",") if p]
    if not (text or pictures) or len(text) > 2000:
        raise Oops("A post needs a picture, or between 1 and 2000 characters.")
    if len(pictures) > MOST_PICTURES or not all(PICTURE_ID.fullmatch(p) for p in pictures):
        raise Oops("Those pictures don't look right.")
    if wanted not in {c["id"] for c in postable(guild)}:
        raise Oops("I can't post in that channel.")
    channel = guild.get_channel(int(wanted))
    files = [
        discord.File(io.BytesIO(await site.fetch("attached", p)), filename=f"picture{i}{p[p.rindex('.'):]}")
        for i, p in enumerate(pictures, start=1)
    ]
    await channel.send(
        text or None, files=files, allowed_mentions=pinged(text),
        nonce=str(job.get("id", "")).replace("-", "")[:25] or None,
    )
    # Discord posts a ping it won't allow as plain words, and says nothing.
    may = channel.permissions_for(guild.me).mention_everyone
    named = [guild.get_role(int(i)) for i in re.findall(r"<@&(\d{15,22})>", text)]
    mute = [] if may else list(dict.fromkeys(r.name for r in named if r and not r.mentionable))
    if not may and re.search(r"@(?:everyone|here)\b", text):
        mute.insert(0, "everyone")
    return f"Posted in #{channel.name}." + (
        f" Mittens isn't allowed to ping {', '.join(mute)}, so nobody there was told." if mute else "")
