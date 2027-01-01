# cogs/_site_people.py
# -*- coding: utf-8 -*-
"""Members, as the admin panel shows them, and what it asks to have done.

Each rule is checked again when the job arrives, whatever the page showed.
"""
from __future__ import annotations

import time
from datetime import timedelta
from typing import Any, Optional

import discord

from cogs import _site, moderation, _site_leavers
from cogs._site import Oops, asker_of, number
from common import ids, mod_history

KINDS = {"warn", "unwarn", "timeout", "untimeout", "birthday_set", "birthday_remove"}
LINKS = {"invite_dm": "invite", "reset_dm": "reset", "invite_preview": "invite"}
FROM = "from the admin panel"


# ── the list ──────────────────────────────────────────────────────────────────

def _face(member: Any) -> str:
    asset = member.guild_avatar or member.avatar
    return asset.replace(size=64, format="webp").url if asset else ""


def _never(member: Any, act: str) -> str:
    """Why this can't be done to them by anybody, or nothing. Whether the one
    asking is above them is only known once they ask."""
    me = member.guild.me
    if member.id == me.id:
        return "That's Mittens."
    if member.bot:
        return "Bots are looked after in Discord."
    if member.id == member.guild.owner_id:
        return "That's the server's owner."
    if act == "timeout":
        if not me.guild_permissions.moderate_members:
            return "Mittens needs Discord's Time Out Members permission for that."
        if member.guild_permissions.administrator or member.top_role >= me.top_role:
            return "Discord won't let Mittens time them out."
    return ""


def _warnings(guild: Any, uid: int) -> list[dict[str, Any]]:
    """Oldest first. The page says which one it means by its place and its time."""
    out = []
    for row in mod_history.entries(guild.id, uid):
        if row.get("kind") == "warning":
            by = guild.get_member(row.get("by") or 0)
            out.append({
                "reason": row.get("reason") or "No reason", "by": by.display_name if by else "", "at": row["at"], "counts": True,
            })
    return out


def _past(guild: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Time outs, and when one was ended early. Oldest first."""
    out = []
    for row in rows:
        if row.get("kind") in ("timeout", "timeout lifted"):
            by = guild.get_member(row.get("by") or 0)
            what = f"Timed out for {row.get('detail') or 'a while'}" if row["kind"] == "timeout" else "Time out ended early"
            out.append({"what": what, "reason": row.get("reason") or "", "by": by.display_name if by else "", "at": row["at"]})
    return out


def _kind(member: Any) -> str:
    held = {r.id for r in member.roles}
    return "fc" if ids.COZY_GREMLINS_ROLE_ID in held else "friend" if ids.FRESH_MEAT_ROLE_ID in held else ""


def listing(bot: Any, guild: Any) -> Optional[dict[str, Any]]:
    """Everybody. None until Discord has sent the whole list, as half of one
    would look like half the server had left, and lock staff out."""
    if not guild.chunked:
        return None
    book = bot.get_cog("BirthdayCog")
    days = {e.user_id: f"{e.month}-{e.day}" for e in book.store.all_entries()} if book else {}
    record = mod_history.everybody(guild.id)
    warned = {uid for uid, rows in record.items() if any(r.get("kind") == "warning" for r in rows)}
    people = []
    for m in guild.members:
        until = m.timed_out_until
        no = {act: why for act in ("warn", "timeout") if (why := _never(m, act))}
        people.append({
            "id": str(m.id), "name": m.display_name, "user": m.name, "own": m.global_name or m.name, "nick": m.nick or "",
            "face": _face(m), "bot": m.bot, "joined": int(m.joined_at.timestamp()) if m.joined_at else 0,
            "roles": [str(r.id) for r in reversed(m.roles) if not r.is_default()], "kind": _kind(m),
            "quiet": int(until.timestamp()) if until and until.timestamp() > time.time() else 0,
            "character": "", "world": "", "warns": _warnings(guild, m.id) if m.id in warned else [],
            "past": _past(guild, record.get(m.id, [])), "birthday": days.get(m.id, ""), "no": no,
        })
    here = {m.id for m in guild.members}
    left = [{**one, "back": one["id"] in {str(uid) for uid in here}} for one in _site_leavers.everyone()]
    told = {one["id"] for one in left}
    return {
        "counting": 0,      # Mittens doesn't note when people last wrote
        "people": sorted(people, key=lambda p: (p["name"].lower(), p["id"])),
        # A warning stays on the record of somebody who walked out.
        "left": [{**one, "warns": [] if one["back"] or not one["id"] else _warnings(guild, int(one["id"]))} for one in left] + [
            {"id": str(uid), "name": "", "user": "", "at": 0, "joined": 0, "roles": [], "how": "", "by": "", "back": False,
             "warns": _warnings(guild, uid)}
            for uid in sorted(warned - here) if str(uid) not in told
        ],
        "removed": _site_leavers.removed(guild),
        "roles": [
            {"id": str(r.id), "name": r.name, "colour": str(r.colour) if r.colour.value else "", "ours": False}
            for r in reversed(guild.roles) if not r.is_default()
        ],
    }


# ── what is asked for ─────────────────────────────────────────────────────────

async def _log(bot: Any, guild: Any, title: str, target: str, asker: Any, *fields: Any) -> None:
    cog = bot.get_cog("ModLogs")
    if cog is not None:
        await cog._send_log(
            guild, title,
            fields=[("Member", target, True), *fields, ("By", f"{asker.mention} (`{asker.id}`), {FROM}", True)],
        )


async def do(bot: Any, guild: Any, job: dict[str, Any]) -> str:
    kind, uid, asker = job["kind"], number(job.get("who")), asker_of(guild, job)
    member = guild.get_member(uid)
    reason = " ".join(str(job.get("reason", "")).split())[:300]
    if kind == "unwarn":
        return await _unwarn(bot, guild, asker, member, uid, job)
    if member is None or member.bot:
        raise Oops("They aren't in the server any more.")
    if kind.startswith("birthday"):
        return _birthday(bot, member, job)

    why = _never(member, "warn" if kind == "warn" else "timeout")
    if not why and not _site.may_act_on(asker, member):
        why = f"{member.display_name} isn't below you. Mittens won't swat upwards."
    if why:
        raise Oops(why)
    name, target = member.display_name, f"{member.mention} (`{member.id}`)"

    if kind == "warn":
        if not reason:
            raise Oops("Say what the warning is for.")
        given = await moderation.give_warning(member, asker.id, reason)
        if given is None:
            raise Oops("I couldn't save that, so no warning was given. Try again in a moment.")
        n, total, told = given
        await _log(bot, guild, "⚠️ Warning", target, asker, ("Number", f"#{n}", True), ("Reason", reason, False))
        return f"{name} was warned. That makes {total}." + ("" if told else " Their DMs are closed, so they don't know yet.")

    if kind == "timeout":
        length = timedelta(minutes=number(job.get("minutes")))
        if not timedelta(0) < length <= moderation.MAX_TIMEOUT:
            raise Oops("A timeout is between a minute and 28 days.")
        await member.timeout(discord.utils.utcnow() + length, reason=moderation.audit_reason(asker, reason))
        said = moderation.format_duration(length)
        mod_history.record(guild.id, uid, "timeout", asker.id, reason, said)
        await _log(bot, guild, "⏳ Timeout", target, asker, ("Length", said, True), ("Reason", reason or "none given", False))
        return f"{name} is timed out for {said}."

    await member.timeout(None, reason=moderation.audit_reason(asker))
    mod_history.record(guild.id, uid, "timeout lifted", asker.id)
    await _log(bot, guild, "🕊️ Timeout lifted", target, asker)
    return f"{name} can talk again."


async def _unwarn(bot: Any, guild: Any, asker: Any, member: Any, uid: int, job: dict[str, Any]) -> str:
    """If its place and its time no longer agree the list has moved on, and the
    wrong one would go."""
    if member is not None and not _site.may_act_on(asker, member):
        raise Oops(f"{member.display_name} isn't below you.")
    rows = [r for r in mod_history.entries(guild.id, uid) if r.get("kind") == "warning"]
    n = number(job.get("n"))
    if not 0 <= n < len(rows) or rows[n]["at"] != number(job.get("at")):
        raise Oops("Their warnings have changed since. Look again first.")
    try:
        row = mod_history.remove_warning(guild.id, uid, rows[n]["id"])
    except OSError:
        row = None
    if row is None:
        raise Oops("I couldn't save that, so nothing changed.")
    await _log(bot, guild, "↩️ Warning removed", f"<@{uid}> (`{uid}`)", asker,
               ("Number", f"#{row['id']}", True), ("It said", row.get("reason") or "nothing", False))
    return "Warning removed."


def _birthday(bot: Any, member: Any, job: dict[str, Any]) -> str:
    from cogs import birthday  # noqa: PLC0415  (a broken part must not take the rest along)
    book = bot.get_cog("BirthdayCog")
    if book is None:
        raise Oops("The birthday part isn't running.")
    if job["kind"] == "birthday_remove":
        gone = book.store.remove_birthday(member.id)
        if not gone:
            raise Oops("They have no birthday saved." if gone is False else "I couldn't save that, so nothing changed.")
        return f"{member.display_name}'s birthday is removed."
    try:
        day, month = birthday._valid_ddmm(str(job.get("day", "")))
    except ValueError as exc:
        raise Oops(str(exc)) from None
    if book.store.set_birthday(member, day, month) is None:
        raise Oops("I couldn't save that, so nothing changed.")
    return f"{member.display_name}'s birthday is saved."


# ── the panel's own messages to staff ─────────────────────────────────────────

def link_words(job: dict[str, Any], name: str, sender: str) -> str:
    link = f"{_site.SITE}/admin/{LINKS[job['kind']]}/{_site.ASK}#{job['token']}"
    if job["kind"] == "reset_dm":
        return (
            f"Hi {name}! Here's the link to pick a new password for the Cozy Together staff panel:\n<{link}>\n\n"
            "It works once, for 24 hours. If you didn't ask for it, ignore this. Your password stays as it is."
        )
    note = str(job.get("note") or "").strip()
    own = f"**{sender} says:**\n" + "\n".join(f"> {line}" for line in note.splitlines()) + "\n\n" if note else ""
    top = "-# Preview: this is what somebody you invite gets. The link here only opens a sample page.\n" if job["kind"] == "invite_preview" else ""
    return top + (
        f"Hi {name}! You've been invited to the Cozy Together staff panel.\n\n{own}"
        f"Open this link to make your profile and pick a username and password:\n<{link}>\n\n"
        "It works once, and it's only for you, so please don't share it."
    )


async def send_link(guild: Any, job: dict[str, Any], tickets: Any) -> str:
    member = guild.get_member(number(job.get("who")))
    if member is None or member.bot or not job.get("token"):
        raise Oops("They aren't in the server any more.")
    plain, asker = discord.utils.escape_markdown, guild.get_member(number(job.get("by")))
    if job.get("attached") and tickets is None:
        raise Oops("The part that fetches files isn't running.")
    files = await tickets.attached(job["attached"]) if job.get("attached") else []
    words = link_words(job, plain(member.display_name), plain(asker.display_name) if asker else "Staff")
    try:
        await member.send(words, **({"files": files} if files else {}))
    except discord.Forbidden:
        raise Oops(
            f"{member.display_name}'s messages are closed, so the link didn't arrive. "
            "Ask them to allow messages from this server, then send it again."
        ) from None
    return "The preview is in your DMs." if job["kind"] == "invite_preview" else f"{member.display_name} has the link."


async def send_assigned(guild: Any, job: dict[str, Any]) -> str:
    """Tells somebody a ticket is theirs, with what it is about and a way to it."""
    member = guild.get_member(number(job.get("who")))
    if member is None or member.bot:
        raise Oops("They aren't in the server any more, so they weren't told.")
    plain, asker, to = discord.utils.escape_markdown, guild.get_member(number(job.get("by"))), _site.ticket_link(job.get("num"))
    embed = discord.Embed(
        title=f"COZY-{job.get('num')}: {job.get('title', '')}"[:256], url=to, colour=discord.Colour(0xE0708A),
        description=plain(str(job.get("text") or ""))[:1500],
    )
    embed.add_field(name="From", value=plain(str(job.get("from") or "Somebody"))[:200])
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Open the ticket", url=to))
    try:
        await member.send(f"{plain(asker.display_name) if asker else 'Staff'} assigned you a support ticket.", embed=embed, view=view)
    except discord.Forbidden:
        raise Oops(f"It's assigned, but {member.display_name}'s messages are closed, so they weren't told.") from None
    return f"{member.display_name} was told."
