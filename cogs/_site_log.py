# cogs/_site_log.py
# -*- coding: utf-8 -*-
"""The server log on the admin panel: what happened in Discord, in plain words.

`cogs.mod_logs` notices things and adds them here. They wait in a file until the
website has them, so a restart or a website that is down loses nothing.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

from common import storage

log = logging.getLogger("cozy.site")

PATH = storage.DATA_DIR / "server_log.json"
MOST_WAITING = 3000     # the oldest go first, if the website is away that long
AT_ONCE = 50
MOST_TEXT = 4000        # as long as a message can be

# What the page can be narrowed down to. Anything new is under "server".
KINDS = {
    "Message deleted": "messages", "Bulk message delete": "messages", "Message edited": "messages", "Pins updated": "messages",
    "Member updated": "members", "User profile updated": "members",
    "User banned": "staff", "User unbanned": "staff", "Member kicked": "staff", "Purge": "staff",
    "Channel created": "channels", "Channel deleted": "channels", "Channel updated": "channels",
    "Channel locked": "channels", "Channel unlocked": "channels", "Slow mode changed": "channels",
    "Thread created": "channels", "Thread deleted": "channels", "Thread updated": "channels",
    "Voice state updated": "voice",
}
STAFF_WORDS = re.compile(r"warn|time ?out|slowmode|lock", re.I)
# What somebody wrote, which is left exactly as it was apart from the mentions.
WRITTEN = {"Message", "Messages", "Before", "After"}

_waiting: Optional[list[dict[str, Any]]] = None


# ── Discord's shorthand in words ──────────────────────────────────────────────

def names_from(guild: Any) -> Callable[[str, int], str]:
    """Looks up what `<@1>`, `<@&1>` and `<#1>` are called."""
    def name(sort: str, uid: int) -> str:
        found = guild.get_role(uid) if sort == "@&" else guild.get_channel_or_thread(uid) if sort == "#" else guild.get_member(uid)
        return str(getattr(found, "display_name", None) or getattr(found, "name", "")) if found else ""
    return name


def plain(text: Any, name: Callable[[str, int], str], *, written: bool = False) -> str:
    def mention(m: re.Match[str]) -> str:
        sort, uid = m[1].replace("!", ""), int(m[2])
        called = name(sort, uid)
        return ("#" if sort == "#" else "@" if written or sort == "@&" else "") + called if called else f"{sort[0]}{uid}"

    out = re.sub(r"<(@[!&]?|#)(\d+)>", mention, str(text))
    out = re.sub(r"<a?(:\w+:)\d+>", r"\1", out)
    out = re.sub(r"<t:(\d+)(?::\w)?>", lambda m: datetime.fromtimestamp(int(m[1]), timezone.utc).strftime("%d %b %Y, %H:%M UTC"), out)
    if not written:
        out = re.sub(r"\*\*|`", "", out)
    return out[:MOST_TEXT]


def entry(
    title: str, description: Optional[str], fields: Iterable[tuple[str, Any, bool]], at: int, name: Callable[[str, int], str],
    eid: str = "",
) -> dict[str, Any]:
    title = re.sub(r"^[^\w]+", "", title).strip()
    rows = [(key, str(value)) for key, value, *_ in fields if value not in (None, "")]
    who = next((m[1] for key, value in rows if key in ("Author", "Member", "User") and (m := re.search(r"(\d{15,20})", value))), "")
    if not who and (m := re.match(r"<@!?(\d+)>", description or "")):
        who = m[1]
    return {
        "id": eid or uuid.uuid4().hex, "at": at, "title": title, "who": who,
        "kind": KINDS.get(title) or ("staff" if STAFF_WORDS.search(title) else "server"),
        "text": plain(description or "", name),
        "fields": [[key, plain(value, name, written=key in WRITTEN)] for key, value in rows],
    }


# ── on its way to the website ─────────────────────────────────────────────────

def _load() -> list[dict[str, Any]]:
    global _waiting
    if _waiting is None:
        kept = storage.load_json(PATH, default=[])
        _waiting = kept if isinstance(kept, list) else []
    return _waiting


def add(guild: Any, title: str, description: Optional[str], fields: Iterable[tuple[str, Any, bool]]) -> None:
    rows = _load()
    rows.append(entry(title, description, fields, int(time.time()), names_from(guild)))
    del rows[:-MOST_WAITING]
    storage.save_json(PATH, rows)


def waiting() -> list[dict[str, Any]]:
    return _load()[:AT_ONCE]


def sent(rows: list[dict[str, Any]]) -> None:
    """The website has these."""
    gone, kept = {r["id"] for r in rows}, _load()
    kept[:] = [r for r in kept if r["id"] not in gone]
    storage.save_json(PATH, kept)
