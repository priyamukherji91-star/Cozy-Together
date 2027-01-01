# cogs/_site_leavers.py
# -*- coding: utf-8 -*-
"""Who left the server, and who was banned or kicked, for the admin panel.

Discord forgets a member the moment they go, so they are written down as they
do. The first time, the list is filled from the goodbye posts already made, and
the bans and kicks from Discord's own audit log, which goes back 45 days.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Iterable, Optional

import discord

from common import settings, storage

log = logging.getLogger("cozy.site")

LEFT_PATH = storage.DATA_DIR / "leavers.json"
OUT_PATH = storage.DATA_DIR / "removals.json"
MOST_LEFT = 500
MOST_OUT = 1000
ACTIONS = {discord.AuditLogAction.ban: "banned", discord.AuditLogAction.kick: "kicked", discord.AuditLogAction.unban: "unbanned"}
# Somebody is gone and the audit log says why at about the same moment.
NEAR = 120
_GOODBYE = re.compile(r"^\*\*(.+) left the server\*\*$", re.S)
_ID = re.compile(r"/(?:users|avatars)/(\d{15,22})/")
# What Mittens writes as the reason when somebody asked for it: see `audit_reason`.
_ASKED = re.compile(r"^by (.+) \(\d{15,22}\)(?:: )?", re.S)

# Why the page can't show who was banned or kicked.
trouble = ""


def _held(path: Any, empty: dict[str, Any]) -> dict[str, Any]:
    held = storage.load_json(path, default=None)
    return held if isinstance(held, dict) else empty


# ── who left ──────────────────────────────────────────────────────────────────

def _left() -> dict[str, Any]:
    return _held(LEFT_PATH, {"filled": False, "left": []})


def _keep(new: list[dict[str, Any]], *, filled: bool = False) -> None:
    held = _left()
    rows = sorted([*held["left"], *new], key=lambda one: one["at"])[-MOST_LEFT:]
    storage.save_json(LEFT_PATH, {"filled": filled or held["filled"], "left": rows})


def note(member: Any) -> None:
    _keep([{
        "id": str(member.id), "name": member.display_name, "user": member.name, "at": int(time.time()),
        "joined": int(member.joined_at.timestamp()) if member.joined_at else 0,
        "roles": [r.name for r in reversed(member.roles) if not r.is_default()], "how": "left", "by": "",
    }])


def everyone() -> list[dict[str, Any]]:
    """Newest first, each with how they went."""
    out = [r for r in _out()["rows"] if r["how"] != "unbanned" and r["at"]]
    rows = []
    for one in sorted(_left()["left"], key=lambda one: -one["at"]):
        why = next((r for r in out if r["id"] == one["id"] and abs(r["at"] - one["at"]) < NEAR), None)
        rows.append({**one, "how": why["how"], "by": why["by"]} if why else one)
    return rows


def from_post(embed: discord.Embed, at: int) -> Optional[dict[str, Any]]:
    """One goodbye post read back, or None if it is not one."""
    said = _GOODBYE.match(embed.description or "")
    if said is None:
        return None
    face = _ID.search((embed.thumbnail.url if embed.thumbnail else "") or "")
    return {"id": face[1] if face else "", "name": said[1], "user": "", "at": at, "joined": 0, "roles": [], "how": "", "by": ""}


async def fill(guild: Any) -> None:
    """Once: everybody the goodbye posts tell of."""
    if _left()["filled"]:
        return
    channel, found = guild.get_channel(settings.channel_id("welcome")), []
    if isinstance(channel, discord.TextChannel):
        async for message in channel.history(limit=5000):
            if message.author.id == guild.me.id and message.embeds:
                if one := from_post(message.embeds[0], int(message.created_at.timestamp())):
                    found.append(one)
    # Anybody who went since this began is in the posts as well.
    seen = [(one["name"], one["at"]) for one in _left()["left"]]
    _keep([one for one in found if not any(n == one["name"] and abs(at - one["at"]) < NEAR for n, at in seen)], filled=True)


# ── who was banned or kicked ──────────────────────────────────────────────────

def _out() -> dict[str, Any]:
    return _held(OUT_PATH, {"rows": [], "banned": []})


def _save(rows: Iterable[dict[str, Any]], banned: Iterable[str]) -> None:
    storage.save_json(OUT_PATH, {"rows": sorted(rows, key=lambda r: r["at"])[-MOST_OUT:], "banned": sorted(banned)})


def _row(guild: Any, entry: Any) -> dict[str, Any]:
    target, by, reason = entry.target, entry.user, entry.reason or ""
    asked = _ASKED.match(reason) if by is not None and by.id == guild.me.id else None
    return {
        "entry": str(entry.id), "id": str(getattr(target, "id", "")), "how": ACTIONS[entry.action], "at": int(entry.created_at.timestamp()),
        # Somebody who is gone is often no more than an id to Discord here.
        "name": getattr(target, "display_name", "") or "", "user": getattr(target, "name", "") or "",
        "by": asked[1] if asked else getattr(by, "display_name", "") or "", "reason": reason[asked.end():] if asked else reason,
    }


def noticed(guild: Any, entry: Any) -> None:
    """An entry of the audit log, as it is made."""
    if entry.action not in ACTIONS:
        return
    held, row = _out(), _row(guild, entry)
    if any(r["entry"] == row["entry"] for r in held["rows"]):
        return
    banned = set(held["banned"])
    if row["how"] == "banned":
        banned.add(row["id"])
    elif row["how"] == "unbanned":
        banned.discard(row["id"])
    _save([*held["rows"], row], banned)


async def catch_up(guild: Any) -> None:
    """What happened while Mittens was away, and every ban there is now."""
    global trouble
    may = guild.me.guild_permissions
    lacks = [name for name, has in (("View Audit Log", may.view_audit_log), ("Ban Members", may.ban_members)) if not has]
    trouble = f"Mittens needs Discord's {' and '.join(lacks)} permission{'s' if len(lacks) > 1 else ''} to see all of this." if lacks else ""
    found, now_banned = [], None
    if may.view_audit_log:
        for action in ACTIONS:
            async for entry in guild.audit_logs(limit=300, action=action):
                found.append(_row(guild, entry))
    if may.ban_members:
        now_banned = [b async for b in guild.bans(limit=None)]
    held = _out()
    known = {r["entry"] for r in held["rows"]}
    rows = [*held["rows"], *(r for r in found if r["entry"] not in known)]
    if now_banned is None:
        last = {r["id"]: r["how"] for r in sorted(rows, key=lambda r: r["at"]) if r["how"] != "kicked"}
        _save(rows, {uid for uid, how in last.items() if how == "banned"})
        return
    told = {r["id"] for r in rows if r["how"] == "banned"}
    for ban in now_banned:
        uid = str(ban.user.id)
        for r in rows:
            if r["id"] == uid and not r["name"]:
                r["name"], r["user"] = ban.user.display_name, ban.user.name
        if uid not in told:     # from before the audit log begins
            rows.append({"entry": "ban-" + uid, "id": uid, "how": "banned", "at": 0, "name": ban.user.display_name, "user": ban.user.name,
                         "by": "", "reason": ban.reason or ""})
    _save(rows, {str(b.user.id) for b in now_banned})


def removed(guild: Any) -> dict[str, Any]:
    """For the page, newest first."""
    held = _out()
    names = {one["id"]: (one["name"], one["user"]) for one in _left()["left"] if one["id"]}
    rows = []
    for r in sorted(held["rows"], key=lambda r: -r["at"]):
        name, user = (r["name"], r["user"]) if r["name"] else names.get(r["id"], ("", ""))
        rows.append({**r, "name": name, "user": user})
    return {"list": rows, "banned": held["banned"], "trouble": trouble}
