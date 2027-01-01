# cogs/_site.py
# -*- coding: utf-8 -*-
"""Talking to the admin panel on wonderlandmayhem.com, which Cozy has a side of.

The website can't reach the bot, so the bot does the asking. What it may see
and change there is decided by its token, which is Cozy's own. Without one set
nothing here does anything.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Optional

import aiohttp

from common import permissions
from cogs import moderation

log = logging.getLogger("cozy.site")

TOKEN = os.getenv("COZY_PANEL_TOKEN", "").strip()
SITE = os.getenv("PANEL_SITE", "https://wonderlandmayhem.com").rstrip("/")
# Tells the website's login pages whose they are. Anything private goes after
# the #, which never reaches a server's log or a link preview.
ASK = "?community=cozy"


class Oops(Exception):
    """Something that can't be done, worded for whoever asked for it."""


def number(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def ticket_link(num: Any) -> str:
    return f"{SITE}/admin/requests/{ASK}#COZY-{num}"


def asker_of(guild: Any, job: dict[str, Any]) -> Any:
    """Whoever pressed the button on the website."""
    member = guild.get_member(number(job.get("by")))
    if member is None:
        raise Oops("Whoever asked for that isn't in the server.")
    return member


def may_act_on(asker: Any, target: Any) -> bool:
    """The rule /warn and /timeout have, except that Mittens' owner may act on
    anybody but the server's owner, whom Discord protects."""
    if target.id == target.guild.owner_id:
        return False
    return permissions.is_owner(asker) or moderation.outranks(asker, target)


class Website:
    """One connection to it, shared by everything a cog asks for."""

    def __init__(self) -> None:
        self._session: Optional[aiohttp.ClientSession] = None

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"Authorization": f"Bearer {TOKEN}"}, timeout=aiohttp.ClientTimeout(total=60),
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def post(self, path: str, **what: Any) -> dict[str, Any]:
        return await self._call("POST", path, **what)

    async def ask(self, path: str) -> dict[str, Any]:
        return await self._call("GET", path)

    async def _call(self, method: str, path: str, **what: Any) -> dict[str, Any]:
        try:
            async with self._http().request(method, f"{SITE}/api/admin/{path}", **what) as resp:
                if resp.status == 200:
                    return await resp.json(content_type=None)
                if resp.status in (400, 404, 429):
                    said = await resp.json(content_type=None)
                    raise Oops(str(said.get("error") or "The website said no."))
                log.warning("the website answered %s", resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.warning("no answer from the website: %r", exc)
        raise Oops("I couldn't reach the website. Try again in a few minutes.")

    async def fetch(self, path: str, file_id: str) -> bytes:
        try:
            async with self._http().get(f"{SITE}/api/admin/{path}", params={"id": file_id}) as resp:
                if resp.status == 200:
                    return await resp.read()
                log.warning("a file wasn't there: %s", resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            log.warning("could not fetch a file: %r", exc)
        raise Oops("A file couldn't be fetched, so nothing was sent. Try again.")
