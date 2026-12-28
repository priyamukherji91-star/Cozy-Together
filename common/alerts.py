# common/alerts.py
# -*- coding: utf-8 -*-
"""Collects errors from the log so a cog can tell staff about them.

Set up in `bot.py` before any cog loads, so a cog that fails to load is caught.
"""
from __future__ import annotations

import logging
import re
import time
from collections import deque
from dataclasses import dataclass

# Things that look like a password, which must never reach a channel.
_SECRETS = re.compile(
    r"(api/webhooks/\d+/)[\w-]+|(\bsk-)[\w-]{12,}|\b[\w-]{23,28}\.[\w-]{6}\.[\w-]{27,}"
)


@dataclass
class Problem:
    where: str
    text: str
    at: float
    count: int = 1


class Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.started = time.time()
        self.total = 0
        self.waiting: dict[str, Problem] = {}
        self.recent: deque[Problem] = deque(maxlen=5)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = record.getMessage()
            if text.startswith("Attempting a reconnect"):
                return      # Discord dropping the line for a moment is normal
            if record.exc_info and record.exc_info[0]:
                text += f"\n{record.exc_info[0].__name__}: {record.exc_info[1]}"
            text = _SECRETS.sub(lambda m: (m[1] or m[2] or "") + "[hidden]", text)[:600]
            self.total += 1
            # The same fault with a different message id in it is the same fault.
            key = record.name + str(record.msg) + str(record.exc_info and record.exc_info[0])
            if key in self.waiting:
                self.waiting[key].count += 1
                return
            problem = Problem(record.name, text, record.created)
            self.recent.append(problem)
            if len(self.waiting) < 50:
                self.waiting[key] = problem
        except Exception:       # a logging handler must never raise
            pass


collector = Collector()


def install() -> None:
    root = logging.getLogger()
    if collector not in root.handlers:
        root.addHandler(collector)
