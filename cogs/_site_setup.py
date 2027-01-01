# cogs/_site_setup.py
# -*- coding: utf-8 -*-
"""Mittens' picture, his status, the role menus, what he posts for members to
press, and his backup, as the admin panel shows and changes them.

With these the page does everything the staff panel in Discord does, so that
panel's channel can go.
"""
from __future__ import annotations

import asyncio
import io
import random
from datetime import datetime, timezone
from typing import Any

import discord

from cogs import _site_server
from cogs._site import Oops, asker_of, number
from common import lines, permissions, settings

KINDS = {
    "avatar_add", "avatar_remove", "avatar_set", "avatar_sync", "menu_add", "menu_remove", "status_next", "reset_test", "backup_send",
}
# Anything else here asks for Manage Server, as it does in Discord.
ANY_STAFF = {"status_next", "reset_test"}
MOST_ROLES = 25


# ── what the page shows ───────────────────────────────────────────────────────

def _avatar(bot: Any) -> dict[str, Any]:
    from cogs import seasonal_avatar as S  # noqa: PLC0415  (a broken part must not take the rest along)
    cog, today = bot.get_cog("SeasonalAvatar"), datetime.now(S.TIMEZONE).date()
    state = cog._read_state() if cog else {}
    added = {key for key, _, _ in S.custom_windows()}
    return {
        "now": state.get("occasion") or "", "pinned": state.get("override") or "", "due": S.occasion_for(today),
        "url": bot.user.display_avatar.replace(size=256, static_format="png").url if bot.user else "", "keys": S.known_keys(),
        "coming": [
            {"key": key, "start": start.isoformat(), "end": end.isoformat(), "added": key in added}
            for key, start, end in sorted([*S.coming(today), *(w for w in S.custom_windows() if w[2] >= today)], key=lambda w: w[1])
        ],
        "past": [{"key": key, "start": s.isoformat(), "end": e.isoformat(), "added": True} for key, s, e in S.custom_windows() if e < today],
    }


def _menus(guild: Any) -> list[dict[str, Any]]:
    from staffpanel.settings_screens import MENUS, _menu, role_problem  # noqa: PLC0415
    out = []
    for key, label in MENUS.items():
        on = _menu(key)
        held = {rid for _, rid in on}
        out.append({
            "key": key, "label": label, "most": MOST_ROLES, "roles": [{"id": str(rid), "name": name} for name, rid in on],
            "free": [
                {"id": str(r.id), "name": r.name} for r in reversed(guild.roles) if r.id not in held and not role_problem(r)
            ],
        })
    return out


def picture(bot: Any, guild: Any) -> dict[str, Any]:
    return {"avatar": _avatar(bot), "menus": _menus(guild)}


# ── what is asked for ─────────────────────────────────────────────────────────

def _may(guild: Any, job: dict[str, Any], *, administrator: bool = False) -> Any:
    asker = asker_of(guild, job)
    allowed = permissions.is_administrator(asker) if administrator else permissions.is_admin(asker)
    if not (allowed or permissions.is_owner(asker)):
        raise Oops(f"That needs Discord's {'Administrator' if administrator else 'Manage Server'} permission.")
    return asker


async def do(bot: Any, guild: Any, site: Any, job: dict[str, Any]) -> str:
    kind = job["kind"]
    asker = asker_of(guild, job) if kind in ANY_STAFF else _may(guild, job, administrator=kind == "backup_send")
    if kind.startswith("avatar"):
        return await _face(bot, site, job, asker)
    if kind.startswith("menu"):
        return await _role_menu(bot, guild, job)
    if kind == "status_next":
        cog = bot.get_cog("StatusRotator")
        if cog is None:
            raise Oops("The part that changes the status isn't running.")
        await cog._set_random_status()
        return f"The status is now: {cog.now}"
    if kind == "reset_test":
        return await _reset_test(bot, guild)
    return await _send_backup(asker)


async def _face(bot: Any, site: Any, job: dict[str, Any], asker: Any) -> str:
    from cogs import seasonal_avatar as S  # noqa: PLC0415
    cog, kind = bot.get_cog("SeasonalAvatar"), job["kind"]
    if cog is None:
        raise Oops("The part that changes the picture isn't running.")
    key = str(job.get("key", "")).strip().lower()
    try:
        if kind == "avatar_sync":
            on, changed, detail = await cog._apply()
        elif kind == "avatar_set" and not key:
            on, changed, detail = await cog._apply(clear_override=True)
        elif kind == "avatar_set":
            if key not in S.known_keys():
                raise Oops("That picture isn't there any more.")
            on, changed, detail = await cog._apply(set_override=key, force=True)
            if not changed:
                raise Oops(f"The picture didn't change: {detail}.")
            return f"The picture is {on}, and stays that way until it's given back to the calendar."
        elif kind == "avatar_remove":
            if not await asyncio.to_thread(S.remove_custom, key):
                raise Oops("Only pictures that were added by hand can be removed.")
            state = cog._read_state()
            if key in (state.get("occasion"), state.get("override")):
                await cog._apply(clear_override=state.get("override") == key, force=True)
            return f"{key} is removed."
        else:
            return await _add_face(cog, site, job, asker, key)
    except S.AvatarError as exc:
        raise Oops(str(exc)) from None
    return f"The picture is {on} now." if changed else f"The picture is {on}: {detail}."


async def _add_face(cog: Any, site: Any, job: dict[str, Any], asker: Any, key: str) -> str:
    from cogs import seasonal_avatar as S  # noqa: PLC0415
    key, first, last = S.check_key(key), S.parse_day(str(job.get("start", ""))), S.parse_day(str(job.get("end", "")))
    S.check_window(first, last, ignore=key)
    wanted = str(job.get("files", ""))
    if not _site_server.PICTURE_ID.fullmatch(wanted):
        raise Oops("Pick a picture.")
    raw = await site.fetch("attached", wanted)
    await asyncio.to_thread(S.add_custom, key, raw, first, last, asker.id)
    pin = cog._read_state().get("override")
    if pin and pin != key:
        return f"{key} is saved. {pin} is being held, so it waits until that is given back to the calendar."
    if first <= datetime.now(S.TIMEZONE).date() <= last:
        _, changed, detail = await cog._apply(force=True)
        return f"{key} is saved, and up now." if changed else f"{key} is saved, but it isn't up yet: {detail}."
    return f"{key} is saved. It goes up on {first:%d %b %Y}."


async def _role_menu(bot: Any, guild: Any, job: dict[str, Any]) -> str:
    from staffpanel.settings_screens import MENUS, _menu, role_problem  # noqa: PLC0415
    key, rid = str(job.get("menu", "")), number(job.get("role"))
    if key not in MENUS:
        raise Oops("That menu isn't there any more.")
    rows = _menu(key)
    if job["kind"] == "menu_add":
        role = guild.get_role(rid)
        why = role_problem(role) if role else "That role isn't there any more."
        if any(r == rid for _, r in rows):
            why = "That one is already on the menu."
        elif len(rows) >= MOST_ROLES:
            why = f"The menu is full. Discord allows {MOST_ROLES}."
        if why:
            raise Oops(why)
        rows = [*rows, (role.name[:80], rid)]
    else:
        rows = [row for row in rows if row[1] != rid]
        if not rows:
            raise Oops("A menu needs at least one role.")
    if not settings.set_role_menu(key, rows):
        raise Oops("I couldn't save that, so nothing changed. Try again in a moment.")
    cog = bot.get_cog("WelcomeSetup")
    if cog is None or not await cog.refresh_role_menus(guild):
        return "Saved, but the menu in Discord couldn't be updated. Post it again under Discord panels."
    return f"The {MENUS[key]} menu is changed."


async def _reset_test(bot: Any, guild: Any) -> str:
    cog, channel = bot.get_cog("FFXIVResets"), settings.staff_output(guild)
    if cog is None or channel is None:
        raise Oops("The part that posts resets isn't running." if cog is None else "I can't find a staff channel to send it to.")
    which, title = random.choice((("resets.daily", "☀️ Daily Reset (FFXIV)"), ("resets.weekly", "🗓️ Weekly Reset (FFXIV)")))
    await cog._post_embed(guild, title=title, body=lines.pick(which), channel_id=channel.id)
    return f"A test is in #{channel.name}."


async def _send_backup(asker: Any) -> str:
    """To whoever asked and nobody else, as /backup does."""
    from cogs import backup  # noqa: PLC0415
    parts, too_big = await asyncio.to_thread(backup.plan_parts, backup.PART_BYTES)
    if not parts:
        raise Oops("There's nothing saved yet.")
    day = datetime.now(timezone.utc).date().isoformat()
    for n, paths in enumerate(parts, 1):
        raw = await asyncio.to_thread(backup.zip_part, paths)
        try:
            await asker.send(
                f"Backup, part {n} of {len(parts)}. Keep it private: it has birthdays and staff notes in it.",
                file=discord.File(io.BytesIO(raw), filename=f"mittens-{day}-{n}.zip"),
            )
        except discord.Forbidden:
            raise Oops("Your DMs are closed, so it couldn't be sent. Open them and try again.") from None
    return "The backup is in your DMs." + (f" Too big to include: {', '.join(map(str, too_big))[:150]}" if too_big else "")


async def post_again(bot: Any, guild: Any, job: dict[str, Any]) -> str:
    """The pet panel, or the gate and the role menus."""
    _may(guild, job)
    if job.get("post") == "pets":
        cog = bot.get_cog("PetCare")
        channel = cog._channel() if cog else None
        if channel is None:
            raise Oops("The pet channel can't be seen, or that part isn't running.")
        cog._panel = None           # whatever it was pointing at may be gone
        if not await cog._place_panel(channel, force=True, sweep=True):
            raise Oops("I couldn't post it. Check that I have Send Messages and Embed Links there.")
        return f"The pet panel is in #{channel.name}."
    cog = bot.get_cog("WelcomeSetup")
    if cog is None:
        raise Oops("The part that does that isn't running.")
    done = await cog.post_doors(guild)
    failed = [name for name, channel in done if channel is None]
    if failed:
        raise Oops(f"I couldn't post the {' or the '.join(failed)}. Check that I can post in those channels.")
    return "Posted again in " + " and ".join(f"#{channel.name}" for _, channel in done) + "."


