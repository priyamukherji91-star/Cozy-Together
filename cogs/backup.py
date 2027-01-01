# cogs/backup.py
# -*- coding: utf-8 -*-
"""Copies of everything the bot remembers.

Three layers, because they cover different accidents:

* A daily zip of the JSON files, kept on the volume for two weeks. That undoes
  a bad edit or a damaged file, but goes down with the volume.
* Once a week, the lot, photos included, posted in a private channel that staff
  pick on the panel. Off until they do.
* `/backup`, which hands an administrator the lot, photos included, to keep
  somewhere else. Only the person who ran it sees the files.
"""
from __future__ import annotations

import asyncio
import io
import logging
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

from common import ids, settings, storage

log = logging.getLogger("cozy.backup")

BACKUP_DIR = storage.DATA_DIR / "backups"
KEEP = 14
SENT_PATH = storage.DATA_DIR / "backup_sent.json"
BETWEEN_POSTS = timedelta(days=7)
PART_BYTES = 8 * 1024 * 1024
SKIP_DIRS = {"backups", "lost+found"}


def write_snapshot(today: str, *, again: bool = False) -> bool:
    """Zip the JSON files, once a day. True if a new one was written. `again`
    replaces the one there already is."""
    target = BACKUP_DIR / f"data-{today}.zip"
    if target.exists() and not again:
        return False
    files = sorted(storage.DATA_DIR.glob("*.json"))
    if not files:
        return False
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for path in files:
            z.write(path, path.name)
    tmp.replace(target)
    for old in sorted(BACKUP_DIR.glob("data-*.zip"))[:-KEEP]:
        old.unlink(missing_ok=True)
    return True


def plan_parts(limit: int) -> tuple[list[list[Path]], list[Path]]:
    """Split everything into zips under `limit`. Returns (parts, too big)."""
    parts: list[list[Path]] = []
    too_big: list[Path] = []
    room = 0
    for path in sorted(storage.DATA_DIR.rglob("*")):
        inside = path.relative_to(storage.DATA_DIR)
        if inside.parts[0] in SKIP_DIRS or path.suffix == ".tmp" or not path.is_file():
            continue
        size = path.stat().st_size + 512      # the zip's own entry for it
        if size > limit:
            too_big.append(inside)
            continue
        if not parts or size > room:
            parts.append([])
            room = limit
        parts[-1].append(path)
        room -= size
    return parts, too_big


def zip_part(paths: list[Path]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path in paths:
            z.write(path, path.relative_to(storage.DATA_DIR).as_posix())
    return buf.getvalue()


class Backup(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.daily_snapshot.start()

    async def cog_unload(self) -> None:
        self.daily_snapshot.cancel()

    @tasks.loop(hours=6)
    async def daily_snapshot(self) -> None:
        try:
            today = datetime.now(timezone.utc).date().isoformat()
            if await asyncio.to_thread(write_snapshot, today):
                log.info("[backup] wrote the snapshot for %s", today)
        except Exception:
            log.exception("[backup] snapshot failed")
        try:
            await self.weekly_copy(datetime.now(timezone.utc))
        except Exception:
            log.exception("[backup] the weekly copy failed")

    @daily_snapshot.before_loop
    async def _ready(self) -> None:
        await self.bot.wait_until_ready()

    async def weekly_copy(self, now: datetime) -> bool:
        """Post everything in the channel staff picked, if a week has passed."""
        cid = settings.channel_id("backup")
        guild = self.bot.get_guild(ids.GUILD_ID)
        if cid is None or guild is None:
            return False
        sent = storage.load_json(SENT_PATH, default={}).get("at")
        if storage.is_unreadable(SENT_PATH) or (
            sent and now - datetime.fromisoformat(sent) < BETWEEN_POSTS
        ):
            return False
        # Checked every time: a private channel can be opened up later.
        channel = guild.get_channel(cid)
        setting = next(c for c in settings.CHANNELS if c.key == "backup")
        problem = settings.problem_with(setting, channel)
        if problem:
            log.error("[backup] the weekly copy wasn't posted: %s", problem)
            return False
        parts, too_big = await asyncio.to_thread(plan_parts, PART_BYTES)
        for n, paths in enumerate(parts, 1):
            raw = await asyncio.to_thread(zip_part, paths)
            await channel.send(
                f"💾 Weekly backup, part {n} of {len(parts)}. Private: it has birthdays and warnings in it.",
                file=discord.File(io.BytesIO(raw), filename=f"mittens-{now.date().isoformat()}-{n}.zip"),
            )
        if too_big:
            log.error("[backup] too big for the weekly copy: %s", ", ".join(map(str, too_big)))
        storage.save_json(SENT_PATH, {"at": now.isoformat()})
        return True

    @staticmethod
    def last_backups() -> tuple[str | None, str | None]:
        """When the daily and weekly copies were last made, for the health screen."""
        daily = sorted(BACKUP_DIR.glob("data-*.zip"))
        sent = storage.load_json(SENT_PATH, default={}).get("at")
        return (
            f"<t:{int(daily[-1].stat().st_mtime)}:R>" if daily else None,
            f"<t:{int(datetime.fromisoformat(sent).timestamp())}:R>" if sent else None,
        )

    @app_commands.command(
        name="backup", description="Download a copy of everything Mittens remembers (admin only)."
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def backup(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        parts, too_big = await asyncio.to_thread(plan_parts, PART_BYTES)
        if not parts:
            return await interaction.followup.send("There's nothing saved yet.", ephemeral=True)

        day = datetime.now(timezone.utc).date().isoformat()
        for n, paths in enumerate(parts, 1):
            raw = await asyncio.to_thread(zip_part, paths)
            text = f"Part {n} of {len(parts)}. Keep it private: it has birthdays and staff notes in it."
            if n == len(parts) and too_big:
                text += "\n⚠️ Too big to include: " + ", ".join(str(p) for p in too_big)[:1500]
            await interaction.followup.send(
                text,
                file=discord.File(io.BytesIO(raw), filename=f"mittens-{day}-{n}.zip"),
                ephemeral=True,
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Backup(bot))
