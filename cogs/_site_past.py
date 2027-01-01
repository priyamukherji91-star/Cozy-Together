# cogs/_site_past.py
# -*- coding: utf-8 -*-
"""Events that are over, for the admin panel. Discord drops an event the moment
it ends, so the ones there are are written down, and one that is gone from the
list is over. The first time, older ones are read from their threads.
"""
from __future__ import annotations

import re
import time
from typing import Any

import discord

from common import settings, storage

PATH = storage.DATA_DIR / "event_history.json"
MOST = 500
_TIME = re.compile(r"<t:(\d+)(?::\w)?>")


def _held() -> dict[str, Any]:
    held = storage.load_json(PATH, default=None)
    return held if isinstance(held, dict) else {"filled": False, "live": [], "past": []}


def _save(held: dict[str, Any]) -> None:
    held["past"] = sorted(held["past"], key=lambda e: e["at"])[-MOST:]
    storage.save_json(PATH, held)


def everything() -> list[dict[str, Any]]:
    """Newest first."""
    return sorted(_held()["past"], key=lambda e: -e["at"])


def compare(live: list[dict[str, Any]]) -> None:
    """What there is now, straight from Discord. Whatever was there and isn't any more is over."""
    held = _held()
    if live == held["live"]:
        return
    there, now = {e["id"] for e in live}, time.time()
    told = {e["id"] for e in held["past"]}
    held["past"] += [
        {**e, "how": "ended" if e["started"] or e["at"] <= now else "cancelled"}
        for e in held["live"] if e["id"] not in there and e["id"] not in told
    ]
    held["live"] = live
    _save(held)


def from_thread(tid: int, name: str, link: str, opening: str, notes: str, later: list[str]) -> list[dict[str, Any]]:
    """The events one thread tells of: its own, and the repeats that were added in it."""
    when = _TIME.search(opening)
    if when is None:
        return []
    off = {int(m[1]) for text in later if text.startswith("❌") and (m := _TIME.search(text))}
    at = [int(when[1]), *(int(u) for text in later if text.startswith("🔁") for u in _TIME.findall(text))]
    return [
        {"id": f"{tid}-{n}", "name": name, "notes": notes, "at": t, "ends": 0, "room": "", "where": "", "thread": link, "started": False,
         "keen": 0, "host": "", "link": "", "how": "cancelled" if t in off else "ended"}
        for n, t in enumerate(dict.fromkeys(at))
    ]


async def fill(guild: Any) -> None:
    """Once: what the events forum still tells of."""
    if _held()["filled"]:
        return
    from cogs import events  # noqa: PLC0415
    forum, found = guild.get_channel(settings.channel_id("event_forum")), []
    if isinstance(forum, discord.ForumChannel):
        threads = [*forum.threads, *[t async for t in forum.archived_threads(limit=None)]]
        for thread in {t.id: t for t in threads}.values():
            if thread.owner_id != guild.me.id:
                continue
            said = [m.content async for m in thread.history(limit=200, oldest_first=True) if m.author.id == guild.me.id]
            if said:
                found += from_thread(thread.id, thread.name, thread.jump_url, said[0], events.notes_of(said[0]), said[1:])
    held = _held()
    # One noted since, or still to come, is there already or will be.
    known = {(e["thread"], e["at"]) for e in [*held["past"], *held["live"]]}
    held["past"] += [e for e in found if e["at"] < time.time() and (e["thread"], e["at"]) not in known]
    held["filled"] = True
    _save(held)
