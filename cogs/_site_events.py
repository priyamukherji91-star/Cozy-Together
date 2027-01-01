# cogs/_site_events.py
# -*- coding: utf-8 -*-
"""Events, as the admin panel shows and changes them.

Everything goes through what /event and its sisters use, so one made on the page
gets its thread, its announcement and its reminder like any other.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import discord

from cogs import _site_past
from cogs._site import Oops, asker_of, number
from common import permissions

log = logging.getLogger("cozy.site")

KINDS = {"native_make", "native_edit", "native_cancel", "native_repeat", "native_move", "native_cancel_all"}
MOST_PAST = 200
LOOK_EVERY = 60
LIVE = (discord.EventStatus.scheduled, discord.EventStatus.active)

# Said on the page when repeats that were being added in the background stopped short.
notice = ""
_adding: set[asyncio.Task[None]] = set()
AT_ONCE = 8         # more than this would hold up everything else the page asks for
_held: tuple[float, list[dict[str, Any]]] = (0.0, [])


# ── what the page shows ───────────────────────────────────────────────────────

def _one(event: Any, guild: Any) -> dict[str, Any]:
    from cogs import events  # noqa: PLC0415  (a broken part must not take the rest along)
    by = guild.get_member(event.creator_id or 0)
    where = event.location or ""
    return {
        "id": str(event.id), "name": event.name, "notes": events._without_thread_link(event.description),
        "at": int(event.start_time.timestamp()), "ends": int(event.end_time.timestamp()) if event.end_time else 0,
        "room": str(event.channel_id or ""), "where": "" if where.startswith("https://discord.com/") else where,
        "thread": where if where.startswith("https://discord.com/") else "",
        "started": event.status is discord.EventStatus.active, "keen": event.user_count or 0,
        "host": by.display_name if by and by.id != guild.me.id else "", "link": event.url,
    }


async def picture(guild: Any) -> dict[str, Any]:
    global _held
    at, rows = _held
    if time.time() - at > LOOK_EVERY:
        try:
            rows = [_one(e, guild) for e in await guild.fetch_scheduled_events(with_counts=True) if e.status in LIVE]
            _site_past.compare(rows)
        except discord.HTTPException:
            pass        # what was there a minute ago is better than nothing
        _held = time.time(), rows
    from cogs import onboarding  # noqa: PLC0415
    return {
        "events": [], "natives": rows, "events_note": notice, "past_events": _site_past.everything()[:MOST_PAST],
        "voices": [{"id": str(c.id), "name": c.name} for c in guild.voice_channels],
        "pings": [{"id": str(rid), "name": label} for label, rid in onboarding.activity_roles()],
        "no_native": "" if guild.me.guild_permissions.manage_events
        else "Mittens needs Discord's Manage Events permission for that.",
    }


# ── what is asked for ─────────────────────────────────────────────────────────

def _when(at: int) -> datetime:
    return datetime.fromtimestamp(at, timezone.utc)


async def _find(guild: Any, job: dict[str, Any]) -> Any:
    try:
        event = await guild.fetch_scheduled_event(number(job.get("event")))
    except discord.NotFound:
        event = None
    if event is None or event.status not in LIVE:
        raise Oops("That event isn't there any more.")
    return event


async def do(bot: Any, guild: Any, site: Any, job: dict[str, Any]) -> str:
    global _held
    from cogs import events  # noqa: PLC0415
    cog, asker = bot.get_cog("EventsCog"), asker_of(guild, job)
    if cog is None:
        raise Oops("The part that runs events isn't running.")
    if not (permissions.can_run_events(asker) or permissions.is_owner(asker)):
        raise Oops("Events are for Mama Cats, Ghouls and event managers.")
    try:
        return await _do(cog, guild, site, job)
    except events.EventProblem as exc:
        raise Oops(str(exc)) from None
    finally:
        _held = (0.0, _held[1])


async def _do(cog: Any, guild: Any, site: Any, job: dict[str, Any]) -> str:
    from cogs import events  # noqa: PLC0415
    kind = job["kind"]
    if kind == "native_make":
        return await _make(cog, guild, site, job)
    event = await _find(guild, job)
    if kind == "native_cancel":
        if event.status is discord.EventStatus.active:
            await event.end()
            return f"{event.name} has ended."
        await cog.call_off(guild, event)
        return f"{event.name} is cancelled, and people were told."
    if kind in ("native_move", "native_cancel_all"):
        return await _series(cog, guild, event, job)
    if kind == "native_repeat":
        if event.status is not discord.EventStatus.scheduled:
            raise Oops("That event has already started.")
        every, times = number(job.get("every")), number(job.get("times"))
        if every not in (1, 2, 4) or not 1 <= times <= events.MAX_REPEATS:
            raise Oops(f"Pick how far apart, and 1 to {events.MAX_REPEATS} more.")
        if times > AT_ONCE:
            task = asyncio.create_task(_repeat_slowly(cog, guild, event, every, times))
            _adding.add(task)
            task.add_done_callback(_adding.discard)
            return f"Adding {times} more. Discord is slow with this many, so they show up over the next few minutes."
        dates, problem = await cog.repeat(guild, event, every, times)
        if not dates:
            raise Oops(f"No repeats were added. {problem}")
        return f"Added {len(dates)} more." + (f" Then Discord stopped it: {problem}" if problem else "")

    name, words = _words(job)
    under_way = event.status is discord.EventStatus.active
    start = event.start_time if under_way else _when(number(job.get("at")))
    ends = number(job.get("ends"))
    if ends and ends <= max(start.timestamp(), time.time() if under_way else 0):
        raise Oops("It has to end after it starts.")
    # Without an end it stays as long as it was.
    length = _when(ends) - start if ends else event.end_time - event.start_time if event.end_time else None
    _check_length(length)
    moved = await cog.change(guild, event, name, words, start, length)
    return "The event has moved, and people were told." if moved else "Event saved."


async def _repeat_slowly(cog: Any, guild: Any, event: Any, every: int, times: int) -> None:
    global notice
    notice = ""
    try:
        dates, problem = await cog.repeat(guild, event, every, times)
        if problem:
            notice = f"Only {len(dates)} of the {times} repeats of {event.name} were added. Discord said: {problem}"
    except Exception:
        log.exception("could not add repeats")
        notice = f"Not all repeats of {event.name} could be added. Check the list before adding more."


async def _series(cog: Any, guild: Any, event: Any, job: dict[str, Any]) -> str:
    """Move one, or move or cancel it together with the repeats after it. They
    are the ones that share its thread."""
    from cogs import events  # noqa: PLC0415
    if event.status is not discord.EventStatus.scheduled:
        raise Oops("That event has already started.")
    move, rows = job["kind"] == "native_move", [event]
    if (not move or job.get("all")) and (event.location or "").startswith("https://discord.com/"):
        rows += [
            e for e in await guild.fetch_scheduled_events()
            if e.id != event.id and e.location == event.location and e.status is discord.EventStatus.scheduled and e.start_time > event.start_time
        ]
    by = _when(number(job.get("at"))) - event.start_time if move else timedelta()
    if move and event.start_time + by <= datetime.now(timezone.utc):
        raise Oops("That start time is in the past.")
    if move and abs(by) < timedelta(minutes=1):
        raise Oops("That's when it already is.")
    done = 0
    for e in sorted(rows, key=lambda e: e.start_time):
        try:
            if move:
                await cog.change(guild, e, e.name, events._without_thread_link(e.description), e.start_time + by, None)
            else:
                await cog.call_off(guild, e)
        except events.EventProblem as exc:
            raise Oops(f"{done} of {len(rows)} done, and then it stopped. {exc}") from None
        done += 1
    said = "moved, and people were told" if move else "cancelled, and people were told"
    return f"{event.name} is {said}." if done == 1 else f"All {done} are {said}."


def _words(job: dict[str, Any]) -> tuple[str, str]:
    from cogs import events  # noqa: PLC0415
    name = " ".join(str(job.get("name", "")).split())
    if not 1 <= len(name) <= events.EVENT_NAME_MAX:
        raise Oops("Give it a name.")
    return name, str(job.get("notes", "")).strip()[:900]      # as /event has it, which leaves room for the thread's link


def _check_length(length: Any) -> None:
    from cogs import events  # noqa: PLC0415
    if length is not None and length > timedelta(minutes=events.MAX_DURATION_MINUTES):
        raise Oops("An event can be a week long at most.")


async def _make(cog: Any, guild: Any, site: Any, job: dict[str, Any]) -> str:
    from cogs import _site_server, events  # noqa: PLC0415
    name, words = _words(job)
    start, ends = _when(number(job.get("at"))), number(job.get("ends"))
    if ends and ends <= start.timestamp():
        raise Oops("It has to end after it starts.")
    end = _when(ends) if ends else start + timedelta(minutes=events.DEFAULT_DURATION_MINUTES)
    _check_length(end - start)
    cover = None
    if picture_id := str(job.get("files", "")):
        if not _site_server.PICTURE_ID.fullmatch(picture_id):
            raise Oops("That picture doesn't look right.")
        cover = await site.fetch("attached", picture_id)
    # Looked up first, so that a role that can't be pinged is said before there is an event.
    ping = None
    if wanted := number(job.get("ping")):
        from cogs import onboarding  # noqa: PLC0415
        if wanted not in {rid for _, rid in onboarding.activity_roles()}:
            raise Oops("That isn't one of the activity roles.")
        ping = events.ping_target(guild, wanted)
    event, _thread, announced = await cog.make(
        guild, name, words, start, end, cover, f"cover{picture_id[picture_id.rindex('.'):]}" if cover else None,
    )
    said = f"{name} is up" + (", with its thread and announcement." if announced else f". {events.NOT_ANNOUNCED}")
    if ping:
        try:
            await events.ping_role(*ping, events.ping_text(name, int(start.timestamp()), events._event_url(guild.id, event.id)))
            said += f" {ping[0].name} was pinged."
        except events.EventProblem as exc:
            said += f" {exc}"
    return said
