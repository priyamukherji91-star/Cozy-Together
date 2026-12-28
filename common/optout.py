# common/optout.py
# -*- coding: utf-8 -*-
"""Things a member has asked to be left out of."""
from __future__ import annotations

from common import storage

PATH = storage.DATA_DIR / "optouts.json"


def _load() -> dict[str, list[int]]:
    data = storage.load_json(PATH, default={})
    return data if isinstance(data, dict) else {}


def everyone_out(what: str) -> set[int]:
    return set(_load().get(what, []))


def is_out(what: str, user_id: int) -> bool:
    return user_id in everyone_out(what)


def toggle(what: str, user_id: int) -> bool | None:
    """Flip it. True if they are now out, False if back in, None if not saved."""
    data = _load()
    out = set(data.get(what, [])) ^ {user_id}
    data[what] = sorted(out)
    return (user_id in out) if storage.save_json(PATH, data) else None
