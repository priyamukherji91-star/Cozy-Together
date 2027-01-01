# common/settings.py
# -*- coding: utf-8 -*-
"""What staff can change from the panel without touching the code.

Read at the moment it's needed rather than at start-up, so a change counts
straight away. Anything never changed uses the default written here.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import discord

from common import ids, storage

PATH = storage.DATA_DIR / "settings.json"


@dataclass(frozen=True)
class ChannelSetting:
    key: str
    label: str
    about: str
    default: Optional[int]
    private: bool = False       # refuse a channel ordinary members can see
    forum: bool = False


@dataclass(frozen=True)
class Switch:
    key: str
    label: str


CHANNELS: tuple[ChannelSetting, ...] = (
    ChannelSetting("reports", "Member reports", "Messages members flag for staff",
                   ids.ADMIN_COMMAND_CHANNEL_ID, private=True),
    ChannelSetting("alerts", "Error alerts", "When something in Mittens breaks",
                   ids.ADMIN_COMMAND_CHANNEL_ID, private=True),
    ChannelSetting("backup", "Weekly backup", "Off until you pick a private channel",
                   None, private=True),
    ChannelSetting("modlog", "Mod log", "Deletions, role changes, timeouts",
                   1440788870663770302, private=True),
    ChannelSetting("levelups", "Level-ups", "Members reaching the level cap", ids.GENERAL_CHANNEL_ID),
    ChannelSetting("birthdays", "Birthdays", "Birthday wishes", 1437582015925850239),
    ChannelSetting("welcome", "Joins and leaves", "Welcome and goodbye posts", 1440723935220994048),
    ChannelSetting("resets", "FFXIV resets", "Daily and weekly reset posts", ids.GENERAL_CHANNEL_ID),
    ChannelSetting("events", "Event announcements", "New events, changes and reminders",
                   ids.GENERAL_CHANNEL_ID),
    ChannelSetting("event_forum", "Event discussions", "A forum: one thread per event",
                   1441764350930063400, forum=True),
    ChannelSetting("activity_pings", "Activity pings", "Where event hosts ping an activity role",
                   1426112638806523985),
    ChannelSetting("tickets", "Support tickets", "The button members open a ticket with",
                   ids.TICKET_CHANNEL_ID),
    ChannelSetting("wall", "Wall of Shame", "Where shamed messages go", 1426306248042614906),
)

SWITCHES: tuple[Switch, ...] = (
    Switch("links", "Fixing X and Instagram links"),
    Switch("daily_reset", "Daily reset post"),
    Switch("weekly_reset", "Weekly reset post"),
    Switch("birthdays", "Birthday wishes"),
    Switch("levelups", "Level-up posts"),
    Switch("welcome", "Welcome posts"),
    Switch("goodbye", "Goodbye posts"),
)

_CHANNELS = {c.key: c for c in CHANNELS}
_SWITCHES = {s.key for s in SWITCHES}


def _load() -> dict[str, Any]:
    data = storage.load_json(PATH, default={})
    return data if isinstance(data, dict) else {}


def _put(group: str, key: str, value: Any) -> bool:
    data = _load()
    data.setdefault(group, {})[key] = value
    return storage.save_json(PATH, data)


def channel_id(key: str) -> Optional[int]:
    return _load().get("channels", {}).get(key) or _CHANNELS[key].default


def is_changed(key: str) -> bool:
    return bool(_load().get("channels", {}).get(key))


def set_channel(key: str, value: Optional[int]) -> bool:
    """None puts the default back."""
    assert key in _CHANNELS, key
    return _put("channels", key, value)


def is_on(key: str) -> bool:
    assert key in _SWITCHES, key
    return _load().get("switches", {}).get(key, True) is not False


def set_switch(key: str, on: bool) -> bool:
    assert key in _SWITCHES, key
    return _put("switches", key, on)


def role_menu(key: str, default: list[tuple[str, int]]) -> list[tuple[str, int]]:
    rows = _load().get("role_menus", {}).get(key)
    return [(str(label), int(rid)) for label, rid in rows] if rows else list(default)


def set_role_menu(key: str, rows: list[tuple[str, int]]) -> bool:
    return _put("role_menus", key, [list(row) for row in rows])


def staff_output(guild: discord.Guild) -> Optional[discord.TextChannel]:
    """Where a test or a list for staff goes: the staff panel's channel, or the
    command channel once that one is gone."""
    for cid in (ids.PANEL_CHANNEL_ID, ids.ADMIN_COMMAND_CHANNEL_ID):
        channel = guild.get_channel(cid)
        if isinstance(channel, discord.TextChannel) and channel.permissions_for(guild.me).send_messages:
            return channel
    return None


# ── is a channel fit for what it's used for ──────────────────────────────────

def members_can_see(channel: discord.abc.GuildChannel) -> bool:
    """Whether ordinary members, not just staff, can open it."""
    guild = channel.guild
    ordinary = [guild.default_role, guild.get_role(ids.FRESH_MEAT_ROLE_ID),
                guild.get_role(ids.COZY_GREMLINS_ROLE_ID)]
    return any(channel.permissions_for(role).view_channel for role in ordinary if role)


def problem_with(setting: ChannelSetting, channel: Any) -> Optional[str]:
    """Why Mittens can't use this channel for that, or None if it's fine."""
    if channel is None:
        return "I can't find that channel."
    if not isinstance(channel, discord.ForumChannel if setting.forum else discord.TextChannel):
        return "That needs to be a forum." if setting.forum else "That needs to be a text channel."
    perms = channel.permissions_for(channel.guild.me)
    if not (perms.view_channel and perms.send_messages and perms.embed_links):
        return "I'm not allowed to post there."
    if setting.key == "backup" and not perms.attach_files:
        return "I'm not allowed to post files there."
    if setting.private and members_can_see(channel):
        return "Ordinary members can see that channel, and this is for staff only."
    return None


def problems(guild: discord.Guild) -> list[str]:
    found = []
    for setting in CHANNELS:
        cid = channel_id(setting.key)
        if cid is None:
            continue
        problem = problem_with(setting, guild.get_channel(cid))
        if problem:
            found.append(f"{setting.label} (<#{cid}>): {problem}")
    return found
