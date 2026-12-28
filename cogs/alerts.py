# cogs/alerts.py
# -*- coding: utf-8 -*-
"""Tells staff when something in Mittens breaks, instead of only the log.

Each kind of error is posted at most once every six hours, however often it
happens, and at most five kinds at a time.
"""
from __future__ import annotations

import logging
import time

import discord
from discord.ext import commands, tasks

from common import ids, settings
from common.alerts import collector

log = logging.getLogger("cozy.alerts")

QUIET_SECONDS = 6 * 3600
MAX_AT_ONCE = 5


class Alerts(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._told: dict[str, float] = {}

    async def cog_load(self) -> None:
        self.tell_staff.start()

    async def cog_unload(self) -> None:
        self.tell_staff.cancel()

    @tasks.loop(minutes=1)
    async def tell_staff(self) -> None:
        # Warnings only in here: an error would alert about the alert.
        try:
            now = time.time()
            self._told = {k: t for k, t in self._told.items() if now - t < QUIET_SECONDS}
            due = [k for k in list(collector.waiting) if k not in self._told][:MAX_AT_ONCE]
            if not due:
                return
            guild = self.bot.get_guild(ids.GUILD_ID)
            setting = next(c for c in settings.CHANNELS if c.key == "alerts")
            channel = guild.get_channel(settings.channel_id("alerts")) if guild else None
            problem = settings.problem_with(setting, channel)
            if problem:
                log.warning("can't post error alerts: %s", problem)
                return
            embed = discord.Embed(
                title="⚠️ Something in Mittens went wrong", colour=discord.Colour.from_str("#ED4245")
            )
            for key in due:
                p = collector.waiting.pop(key)
                self._told[key] = now
                times = f" · {p.count} times" if p.count > 1 else ""
                embed.add_field(
                    name=f"{p.where}{times}"[:256],
                    value=f"<t:{int(p.at)}:R>\n```\n{p.text.replace('```', '')[:900]}\n```",
                    inline=False,
                )
            embed.set_footer(text="The same problem won't be repeated for six hours.")
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            log.warning("could not post an error alert", exc_info=True)

    @tell_staff.before_loop
    async def _ready(self) -> None:
        await self.bot.wait_until_ready()
        guild = self.bot.get_guild(ids.GUILD_ID)
        for problem in settings.problems(guild) if guild else []:
            log.warning("[settings] %s", problem)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Alerts(bot))
