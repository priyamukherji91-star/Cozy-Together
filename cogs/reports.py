# cogs/reports.py
# -*- coding: utf-8 -*-
"""Right-click a message → Apps → **Report to staff**.

It goes to the staff channel only. The person reported isn't told, and neither
is anybody else in the channel.
"""
from __future__ import annotations

import logging
import time

import discord
from discord import app_commands
from discord.ext import commands

from common import permissions, settings

log = logging.getLogger("cozy.reports")

LIMIT, WINDOW = 5, 600.0        # reports per person, and over how many seconds
FAILED = "I couldn't pass that on. Please message a mod directly."


class ReportModal(discord.ui.Modal, title="Report to staff"):
    reason = discord.ui.TextInput(
        label="What's wrong? (optional)", style=discord.TextStyle.paragraph,
        required=False, max_length=500, placeholder="Only staff will see this.",
    )

    def __init__(self, cog: "Reports", message: discord.Message) -> None:
        super().__init__()
        self.cog = cog
        self.message = message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        sent = await self.cog.send(interaction, self.message, self.reason.value.strip())
        await interaction.followup.send(
            "Thank you. Staff have it, and nobody else was told. 🐾" if sent else FAILED, ephemeral=True
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("a report failed", exc_info=error)
        if interaction.response.is_done():
            await interaction.followup.send(FAILED, ephemeral=True)
        else:
            await interaction.response.send_message(FAILED, ephemeral=True)


class HandledButton(discord.ui.DynamicItem[discord.ui.Button], template=r"cozyreport:handled"):
    def __init__(self) -> None:
        super().__init__(discord.ui.Button(
            label="Mark as handled", emoji="✅", style=discord.ButtonStyle.success,
            custom_id="cozyreport:handled",
        ))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):  # noqa: ANN001, ARG003
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        if not permissions.is_staff(interaction.user):
            return await interaction.response.send_message("That's for staff. 🐾", ephemeral=True)
        embed = interaction.message.embeds[0]
        embed.colour = discord.Colour.green()
        embed.add_field(name="Handled by", value=interaction.user.mention, inline=False)
        await interaction.response.edit_message(embed=embed, view=None)


class Reports(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._recent: dict[int, list[float]] = {}
        self._menu = app_commands.ContextMenu(name="Report to staff", callback=self.report)
        self._menu.guild_only = True

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(HandledButton)
        self.bot.tree.add_command(self._menu)

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self._menu.name, type=self._menu.type)

    async def report(self, interaction: discord.Interaction, message: discord.Message) -> None:
        now = time.monotonic()
        self._recent = {
            uid: kept for uid, times in self._recent.items()
            if (kept := [t for t in times if now - t < WINDOW])
        }
        if len(self._recent.get(interaction.user.id, [])) >= LIMIT:
            return await interaction.response.send_message(
                "That's a lot of reports in a short time. If it's urgent, message a mod directly.",
                ephemeral=True,
            )
        await interaction.response.send_modal(ReportModal(self, message))

    async def send(self, interaction: discord.Interaction, message: discord.Message, reason: str) -> bool:
        setting = next(c for c in settings.CHANNELS if c.key == "reports")
        channel = interaction.guild.get_channel(settings.channel_id("reports"))
        problem = settings.problem_with(setting, channel)
        if problem:
            log.error("a member's report could not be delivered: %s", problem)
            return False

        embed = discord.Embed(
            title="🚩 A member reported a message", colour=discord.Colour.orange(),
            description=(message.content or "*No text.*")[:2000], timestamp=message.created_at,
        )
        embed.add_field(name="Written by", value=f"{message.author.mention} (`{message.author.id}`)")
        embed.add_field(name="Reported by", value=f"{interaction.user.mention} (`{interaction.user.id}`)")
        embed.add_field(name="Where", value=f"[Go to message]({message.jump_url})")
        if reason:
            embed.add_field(name="Reason", value=reason, inline=False)
        if message.attachments:
            embed.add_field(
                name="Attachments", value=", ".join(a.filename for a in message.attachments)[:1000], inline=False
            )
        view = discord.ui.View(timeout=None)
        view.add_item(HandledButton())
        try:
            await channel.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("a member's report could not be delivered")
            return False
        self._recent.setdefault(interaction.user.id, []).append(time.monotonic())
        return True


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Reports(bot))
