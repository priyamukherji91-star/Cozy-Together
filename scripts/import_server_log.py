#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Copy what Mittens once posted in the log channel to the admin panel's Server log.

Only reads the channel. Sending it twice adds nothing twice: each goes by the id
of its message. The website keeps a year, so anything older is left out.

    railway run --service worker python scripts/import_server_log.py 1440788870663770302 --dry-run
    railway run --service worker python scripts/import_server_log.py 1440788870663770302
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Optional

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cogs import _site, _site_log  # noqa: E402
from common import ids  # noqa: E402

API = "https://discord.com/api/v10"
YEAR = 365 * 24 * 60 * 60


async def get(http: aiohttp.ClientSession, path: str, **params: Any) -> Any:
    while True:
        async with http.get(API + path, params=params) as r:
            if r.status == 429:
                await asyncio.sleep((await r.json())["retry_after"])
                continue
            r.raise_for_status()
            return await r.json()


async def names(http: aiohttp.ClientSession) -> Any:
    guild = f"/guilds/{ids.GUILD_ID}"
    known: dict[tuple[str, int], str] = {}
    for c in await get(http, guild + "/channels"):
        known["#", int(c["id"])] = c["name"]
    for r in await get(http, guild + "/roles"):
        known["@&", int(r["id"])] = r["name"]
    after = "0"
    while people := await get(http, guild + "/members", limit=1000, after=after):
        for m in people:
            known["@", int(m["user"]["id"])] = m.get("nick") or m["user"].get("global_name") or m["user"]["username"]
        after = people[-1]["user"]["id"]
    return lambda sort, uid: known.get((sort, uid), "")


def read(message: dict[str, Any], embed: dict[str, Any], name: Any) -> dict[str, Any]:
    """One embed, as `_site_log` would have written it."""
    title, said = embed.get("title", ""), embed.get("description") or ""
    fields = [(f["name"], f["value"], True) for f in embed.get("fields", [])]
    edited = re.fullmatch(r"\*\*Before:\*\*\n```(.*)```\n\*\*After:\*\*\n```(.*)```", said, re.S)
    if edited:
        fields, said = [("Before", edited[1], False), ("After", edited[2], False), *fields], ""
    elif title.endswith("Message deleted"):
        fields, said = [("Message", re.sub(r"^```|```$", "", said).replace("*no content*", ""), False), *fields], ""
    elif title.endswith("Bulk message delete"):
        fields, said = [("Messages", said, False), *fields], ""
    fields = [("Link", m[1], n) if key == "Jump" and (m := re.search(r"\((https://[^)]+)\)", value)) else (key, value, n) for key, value, n in fields]
    return _site_log.entry(title, said, fields, int(datetime.fromisoformat(message["timestamp"]).timestamp()), name, message["id"])


async def history(http: aiohttp.ClientSession, channel: int) -> AsyncIterator[dict[str, Any]]:
    before: Optional[str] = None
    while page := await get(http, f"/channels/{channel}/messages", limit=100, **({"before": before} if before else {})):
        for message in page:
            yield message
        before = page[-1]["id"]


async def main() -> None:
    ask = argparse.ArgumentParser(description=__doc__)
    ask.add_argument("channel", type=int)
    ask.add_argument("--dry-run", action="store_true")
    args = ask.parse_args()
    token = os.getenv("DISCORD_TOKEN", "")
    if not token or not _site.TOKEN:
        raise SystemExit("The tokens aren't here. Run it through railway run.")
    async with aiohttp.ClientSession(headers={"Authorization": "Bot " + token}) as http:
        name, rows, other = await names(http), [], 0
        me = (await get(http, "/users/@me"))["id"]
        async for message in history(http, args.channel):
            if message["author"]["id"] != me or not message["embeds"]:
                other += 1
                continue
            row = read(message, message["embeds"][0], name)
            if row["at"] < time.time() - YEAR:
                break
            rows.append(row)
    kinds = {k: sum(r["kind"] == k for r in rows) for k in {r["kind"] for r in rows}}
    print(f"{len(rows)} entries, {kinds}. {other} messages that aren't Mittens' logs.")
    if args.dry_run or not rows:
        return
    site = _site.Website()
    try:
        for i in range(0, len(rows), _site_log.AT_ONCE):
            answer = await site.post("sync", json={"log": rows[i:i + _site_log.AT_ONCE]})
            if not answer.get("logged"):
                raise SystemExit(f"The website didn't keep them, after {i}. Run it again.")
    finally:
        await site.close()
    print("All of them are on the panel.")


if __name__ == "__main__":
    asyncio.run(main())
