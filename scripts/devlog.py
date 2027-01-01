#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Post a dev-log entry to Cozy's Dev corner on the admin panel, as Mittens.

Every change to this bot is supposed to end up as a post there, written for the
people who look after the server rather than for whoever wrote the code.

    railway run --service worker python scripts/devlog.py devlog/panel.md
    railway run --service worker python scripts/devlog.py devlog/*.md --dry-run

`railway run` is how it gets `COZY_PANEL_TOKEN`: there is no copy of it on this
machine. Without it, it says so and stops.

**A post is a file**:

    ---
    title: Mittens now does the thing
    tags: Developments, Done
    ---
    One sentence, in plain words, about what changed.

The website knows the tags, and refuses one it doesn't have. It also goes by the
file's name, so sending the same file twice posts it once.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cogs import _site  # noqa: E402

MAX_BODY = 4000
MAX_TITLE = 100


class Post(NamedTuple):
    path: Path
    title: str
    tags: list[str]
    body: str


def parse(path: Path) -> Post:
    """Read one post file. Fails on anything ambiguous rather than guessing."""
    raw = path.read_text(encoding="utf-8-sig")
    if not raw.startswith("---"):
        raise SystemExit(f"{path}: needs a --- front matter block with title and tags")
    front, sep, body = raw[3:].partition("---")
    if not sep:
        raise SystemExit(f"{path}: front matter is not closed with ---")
    fields: dict[str, str] = {}
    for line in front.strip().splitlines():
        key, _, value = line.partition(":")
        if not value:
            raise SystemExit(f"{path}: can't read front-matter line {line!r}")
        fields[key.strip().lower()] = value.strip()

    title, text = fields.get("title", ""), body.strip()
    tags = [t.strip() for t in fields.get("tags", "").split(",") if t.strip()]
    for what, given, most in (("title", title, MAX_TITLE), ("body", text, MAX_BODY)):
        if not given:
            raise SystemExit(f"{path}: no {what}")
        if len(given) > most:
            raise SystemExit(f"{path}: {what} is {len(given)} characters, the limit is {most}")
    if not tags:
        raise SystemExit(f"{path}: no tags")
    return Post(path, title, tags, text)


async def send(posts: list[Post]) -> int:
    site = _site.Website()
    try:
        for post in posts:
            said = await site.post("dev", json={
                "ref": post.path.stem, "title": post.title, "text": post.body, "tags": post.tags,
            })
            print(f"{'posted' if said.get('posted') else 'already there'}: {post.title}")
    except _site.Oops as exc:
        print(f"{post.path}: {exc}", file=sys.stderr)
        return 1
    finally:
        await site.close()
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    ap = argparse.ArgumentParser(description="Post a dev-log entry to Cozy's Dev corner.")
    ap.add_argument("files", nargs="+", type=Path, help="post files, in the order to post them")
    ap.add_argument("--dry-run", action="store_true", help="print the posts instead of sending them")
    args = ap.parse_args()
    posts = [parse(p) for p in args.files]
    if args.dry_run:
        for post in posts:
            print(f"\ntitle: {post.title}\ntags : {', '.join(post.tags)}\n{post.body}")
        return 0
    if not _site.TOKEN:
        print("No COZY_PANEL_TOKEN. Run this through Railway:\n"
              "  railway run --service worker python scripts/devlog.py …", file=sys.stderr)
        return 2
    return asyncio.run(send(posts))


if __name__ == "__main__":
    raise SystemExit(main())
