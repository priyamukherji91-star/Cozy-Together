# cogs/levelups.py
# -*- coding: utf-8 -*-
"""Congratulates registered members whose jobs reach the level cap.

Once a day each registered character's public Lodestone page is read and
compared with the last time. New ones are saved up and posted together, **at
most once a week**, by name and without pinging: at an expansion launch
everybody levels at once, and that should be one post rather than fifty.

The first look at a character only takes notes, so old levels are never news.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from common import ids, lines, optout, settings, storage
from common.ffxiv import PATH, cap_for

log = logging.getLogger("cozy.levelups")

CHECK_HOUR_UTC = 18
BETWEEN_POSTS = timedelta(days=7)
BETWEEN_PAGES = 3.0         # seconds, to go easy on the Lodestone
MAX_PEOPLE = 15
MAX_JOBS = 4

lines.register(
    "levelups.intro",
    "Level-up posts",
    [
        "Mittens has reviewed your progress and is only mildly disappointed.",
        "Look who finally finished something.",
        "Max level. Mittens reached it years ago, asleep.",
        "The following people have no more excuses.",
        "Congratulations. The reward is more roulettes.",
        "Mittens would clap, but paws.",
    ],
    where="above the list of members who reached max level",
)


def find_new(before: dict[str, int], after: dict[str, int], cap: int) -> list[str]:
    """Jobs that were below the cap last time and are at it now."""
    return [job for job, level in after.items() if level == cap and before.get(job, 0) < cap]


class LevelUps(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.daily.start()

    async def cog_unload(self) -> None:
        self.daily.cancel()

    @tasks.loop(hours=1)
    async def daily(self) -> None:
        try:
            now = datetime.now(timezone.utc)
            state = self._load()
            today = now.date().isoformat()
            if state["checked"] == today or (state["checked"] and now.hour < CHECK_HOUR_UTC):
                return
            if storage.is_unreadable(PATH) or not settings.is_on("levelups"):
                return
            if await self.check(state):
                state["checked"] = today
            await self.post(state, now)
        except Exception:
            log.exception("the level-up check failed")

    @daily.before_loop
    async def _ready(self) -> None:
        await self.bot.wait_until_ready()

    @staticmethod
    def _load() -> dict[str, Any]:
        data = storage.load_json(PATH, default={})
        data = data if isinstance(data, dict) else {}
        for key, empty in (("checked", ""), ("posted", ""), ("cap", 0), ("members", {}), ("waiting", [])):
            data.setdefault(key, empty)
        return data

    async def check(self, state: dict[str, Any]) -> bool:
        """Read everybody's page. False if the Lodestone answered for nobody."""
        cards = self.bot.get_cog("MemberCards")
        registered = storage.load_json(storage.DATA_DIR / "member_cards.json", default={})
        registered = registered.get(str(ids.GUILD_ID), {})
        if cards is None or not registered:
            return False

        seen: dict[str, tuple[str, dict[str, int]]] = {}
        for uid, entry in registered.items():
            profile = await cards._profile(entry["char_id"])
            levels = {
                job: level
                for jobs in (profile or {}).get("JobsByRole", {}).values()
                for job, level, _ in jobs if level
            }
            if levels:      # a private or missing page: keep the old notes
                seen[uid] = (str(entry["char_id"]), levels)
            await asyncio.sleep(BETWEEN_PAGES)

        highest = max((lv for _, levels in seen.values() for lv in levels.values()), default=0)
        state["cap"] = cap_for(highest, state["cap"])
        for uid, (char_id, levels) in seen.items():
            old = state["members"].get(uid)
            if old and old["char_id"] == char_id:
                state["waiting"] += [
                    {"user": uid, "job": job, "level": state["cap"]}
                    for job in find_new(old["levels"], levels, state["cap"])
                ]
            state["members"][uid] = {"char_id": char_id, "levels": levels}
        state["members"] = {u: m for u, m in state["members"].items() if u in registered}
        storage.save_json(PATH, state)
        return bool(seen)

    async def post(self, state: dict[str, Any], now: datetime) -> None:
        if state["posted"] and now - datetime.fromisoformat(state["posted"]) < BETWEEN_POSTS:
            storage.save_json(PATH, state)
            return
        guild = self.bot.get_guild(ids.GUILD_ID)
        channel = guild.get_channel(settings.channel_id("levelups")) if guild else None
        if channel is None:
            return
        out = optout.everyone_out("levelups")
        people: dict[discord.Member, list[str]] = {}
        for row in state["waiting"]:
            who = guild.get_member(int(row["user"]))
            if who is not None and who.id not in out:
                people.setdefault(who, []).append(f"{row['job']} {row['level']}")
        if people:
            rows = []
            for who, jobs in list(people.items())[:MAX_PEOPLE]:
                more = f" and {len(jobs) - MAX_JOBS} more" if len(jobs) > MAX_JOBS else ""
                rows.append(
                    f"• **{discord.utils.escape_markdown(who.display_name)}**: {', '.join(jobs[:MAX_JOBS])}{more}"
                )
            if len(people) > MAX_PEOPLE:
                rows.append(f"…and {len(people) - MAX_PEOPLE} more people.")
            embed = discord.Embed(
                title="🎉 Max level", colour=discord.Colour.gold(),
                description=lines.pick("levelups.intro") + "\n\n" + "\n".join(rows),
            )
            embed.set_footer(text="From your registered characters · /levelup_optout to be left out")
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            state["posted"] = now.isoformat()
        state["waiting"] = []
        storage.save_json(PATH, state)

    @app_commands.command(
        name="levelup_optout", description="Keep yourself out of the level-up posts, or come back in."
    )
    @app_commands.guild_only()
    async def levelup_optout(self, interaction: discord.Interaction) -> None:
        text = {
            None: "I couldn't save that, so nothing changed. Try again in a moment.",
            True: "Done. Your level-ups won't be posted. Run this again to undo it.",
            False: "Done. Your level-ups can be posted again.",
        }[optout.toggle("levelups", interaction.user.id)]
        await interaction.response.send_message(text, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(LevelUps(bot))
