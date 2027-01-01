# common/mod_history.py
# -*- coding: utf-8 -*-
"""What staff have done about each member: warnings, timeouts, releases."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from common import storage

log = logging.getLogger("cozy.mod_history")

PATH = storage.DATA_DIR / "mod_history.json"


def _load() -> dict[str, Any]:
    data = storage.load_json(PATH, default={})
    return data if isinstance(data, dict) else {}


def record(
    guild_id: int, user_id: int, kind: str, by: int, reason: str = "", detail: str = ""
) -> Optional[int]:
    """Add an entry and return its number, or None if it couldn't be saved."""
    data = _load()
    guild = data.setdefault(str(guild_id), {"next": 1, "members": {}})
    number = int(guild["next"])
    guild["next"] = number + 1
    guild["members"].setdefault(str(user_id), []).append({
        "id": number,
        "kind": kind,
        "by": by,
        "at": int(datetime.now(timezone.utc).timestamp()),
        "reason": reason,
        "detail": detail,
    })
    return number if storage.save_json(PATH, data) else None


def entries(guild_id: int, user_id: int) -> list[dict[str, Any]]:
    """Everything on one member, oldest first."""
    return list(_load().get(str(guild_id), {}).get("members", {}).get(str(user_id), []))


def everybody(guild_id: int) -> dict[int, list[dict[str, Any]]]:
    """Everything on everybody, by who it is about."""
    return {int(uid): rows for uid, rows in _load().get(str(guild_id), {}).get("members", {}).items()}


def warned(guild_id: int) -> list[int]:
    """Everybody with a warning on record, here or not."""
    members = _load().get(str(guild_id), {}).get("members", {})
    return [int(uid) for uid, rows in members.items() if any(r.get("kind") == "warning" for r in rows)]


def remove_warning(guild_id: int, user_id: int, number: int) -> Optional[dict[str, Any]]:
    """Take one warning back. None if there is no such warning.

    Warnings only: a timeout happened, and removing the note wouldn't undo it.
    """
    data = _load()
    rows = data.get(str(guild_id), {}).get("members", {}).get(str(user_id), [])
    for row in rows:
        if row.get("id") == number and row.get("kind") == "warning":
            rows.remove(row)
            if not storage.save_json(PATH, data):
                raise OSError("mod history could not be saved")
            return row
    return None
