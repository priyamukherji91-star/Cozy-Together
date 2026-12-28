# common/ffxiv.py
# -*- coding: utf-8 -*-
"""The FFXIV level cap, worked out rather than written down.

It goes up by ten with every expansion. The first registered member seen above
the old cap proves there is a new one, so nobody has to change this on launch day.
"""
from __future__ import annotations

from common import storage

PATH = storage.DATA_DIR / "levelups.json"
BASE_CAP = 100


def cap_for(highest: int, known: int = BASE_CAP) -> int:
    """The cap, given the highest level anybody has been seen at."""
    return max(BASE_CAP, known, -(-highest // 10) * 10)


def level_cap(highest: int = 0) -> int:
    data = storage.load_json(PATH, default={})
    known = data.get("cap", BASE_CAP) if isinstance(data, dict) else BASE_CAP
    return cap_for(highest, known)
