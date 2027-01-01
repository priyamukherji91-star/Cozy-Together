# cogs/_site_channels.py
# -*- coding: utf-8 -*-
"""Locking a channel, slowing it down, and its name and topic, for the admin panel."""
from __future__ import annotations

import asyncio
from typing import Any

import discord

from cogs import moderation
from cogs._site import Oops, asker_of, number
from common import permissions, storage

KINDS = {"lock", "unlock", "slow", "room_edit"}
LOCKS = storage.DATA_DIR / "channel_locks.json"
MOST_SLOW = 21600       # six hours, Discord's own limit
MOST_TOPIC = 1024
NEEDS = {
    "lock": ("manage_roles", "Manage Permissions"),
    "slow": ("manage_channels", "Manage Channel"),
    "edit": ("manage_channels", "Manage Channel"),
}


def refused(channel: Any) -> dict[str, str]:
    """What Mittens can't do in there, and why."""
    may = channel.permissions_for(channel.guild.me)
    return {act: f"Mittens needs Discord's {called} permission in there." for act, (power, called) in NEEDS.items() if not getattr(may, power)}


def locked() -> dict[str, Any]:
    held = storage.load_json(LOCKS, default=None)
    return held if isinstance(held, dict) else {}


async def _say(channel: Any, target: Any, send: Any, reason: str) -> None:
    ow = channel.overwrites_for(target)
    if ow.send_messages is send:
        return
    ow.send_messages = send
    await channel.set_permissions(target, overwrite=None if ow.is_empty() else ow, reason=reason)


async def lock(channel: Any, reason: str) -> None:
    """Only staff can write. What everybody was allowed before is written down
    first, so that a lock that stops halfway can still be undone."""
    guild, everyone = channel.guild, channel.guild.default_role
    staff = [r for uid in sorted(permissions.STAFF_ROLE_IDS) if (r := guild.get_role(uid))]
    shut = [everyone] + [
        t for t, ow in channel.overwrites.items()
        if isinstance(t, discord.Role) and t != everyone and ow.send_messages is True and t.id not in permissions.STAFF_ROLE_IDS and t not in guild.me.roles
    ]
    # Staff and Mittens first: shut out with the rest, he couldn't open it again.
    kept = [guild.me, *staff]
    held = locked()
    # A second lock keeps the first record: what it finds is the lock itself.
    record = held.setdefault(str(channel.id), {})
    for target in [*kept, *shut]:
        record.setdefault(str(target.id), channel.overwrites_for(target).send_messages)
    if not storage.save_json(LOCKS, held):
        raise Oops("I couldn't write down how it was, so nothing was locked. Try again in a moment.")
    for target in kept:
        await _say(channel, target, True, reason)
    for target in shut:
        await _say(channel, target, False, reason)


async def unlock(channel: Any, reason: str) -> None:
    guild, record = channel.guild, locked().get(str(channel.id))
    if record is None:
        raise Oops("It isn't locked, or it wasn't locked from here. Discord's own channel settings can open it.")
    # The other way round, for the same reason as above.
    for uid, was in reversed(list(record.items())):
        target = guild.get_role(int(uid)) or guild.get_member(int(uid))
        if target is not None:
            await _say(channel, target, was, reason)
    held = locked()         # again, as another may have been locked meanwhile
    held.pop(str(channel.id), None)
    storage.save_json(LOCKS, held)


async def do(bot: Any, guild: Any, job: dict[str, Any]) -> str:
    kind, channel, asker = job["kind"], guild.get_channel(number(job.get("channel"))), asker_of(guild, job)
    if not isinstance(channel, discord.TextChannel):
        raise Oops("That channel isn't there any more.")
    why = refused(channel).get({"unlock": "lock", "room_edit": "edit"}.get(kind, kind))
    if why:
        raise Oops(why)
    reason = moderation.audit_reason(asker)
    try:
        if kind == "room_edit":
            return await _rename(channel, job, reason)
        if kind == "slow":
            seconds = number(job.get("seconds"))
            if not 0 <= seconds <= MOST_SLOW:
                raise Oops("Slow mode is six hours at most.")
            await channel.edit(slowmode_delay=seconds, reason=reason)
            said, title = f"Slow mode is {'on' if seconds else 'off'} in #{channel.name}.", "Slow mode changed"
        elif kind == "lock":
            await lock(channel, reason)
            said, title = f"#{channel.name} is locked. Only staff can write in it.", "Channel locked"
        else:
            await unlock(channel, reason)
            said, title = f"#{channel.name} is open again.", "Channel unlocked"
    except discord.Forbidden:
        raise Oops("Discord won't let Mittens do that in there.") from None
    except discord.HTTPException as exc:
        raise Oops(f"Discord wouldn't take it: {exc.text or exc.status}") from None
    logs = bot.get_cog("ModLogs")
    if logs is not None:
        await logs._send_log(guild, title, fields=[
            ("Channel", channel.mention, True), ("By", f"{asker.mention} (`{asker.id}`), from the admin panel", True),
        ])
    return said


async def _rename(channel: Any, job: dict[str, Any], reason: str) -> str:
    name, about = str(job.get("name", "")).strip(), str(job.get("about_text", "")).strip()
    if not 1 <= len(name) <= 100:
        raise Oops("A channel's name is between 1 and 100 characters.")
    if len(about) > MOST_TOPIC:
        raise Oops(f"A topic is {MOST_TOPIC} characters at most.")
    changes = {k: v for k, v, was in (("name", name, channel.name), ("topic", about, channel.topic or "")) if v != was}
    if not changes:
        return "Nothing to change."
    try:
        # Discord takes two of these every ten minutes and makes the third wait,
        # and everything else the page asks for would wait behind it.
        await asyncio.wait_for(channel.edit(**changes, reason=reason), 15)
    except asyncio.TimeoutError:
        raise Oops("Discord only takes two name or topic changes every ten minutes for one channel. Try again in a bit.") from None
    return f"#{channel.name} is saved."
