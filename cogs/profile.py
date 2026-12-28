# cogs/profile.py
# -*- coding: utf-8 -*-
"""`/profile`: one card with a member's character, pets and pronouns.

Only what the server can already see: their roles, their registered character
and their registered pets. Birthdays are left out on purpose.
"""
from __future__ import annotations

import asyncio
import io
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from common import ids, storage

log = logging.getLogger("cozy.profile")

COLOUR = discord.Colour(0xE0708A)
MENU_NAME = "Mittens profile"


class Profile(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._menu = app_commands.ContextMenu(name=MENU_NAME, callback=self.from_menu)
        self._menu.guild_only = True

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self._menu)

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self._menu.name, type=self._menu.type)

    @app_commands.command(name="profile", description="Someone's character, pets and pronouns on one card.")
    @app_commands.describe(member="Whose. Leave empty for your own.")
    @app_commands.guild_only()
    @app_commands.checks.cooldown(2, 20.0)
    async def profile(self, interaction: discord.Interaction, member: Optional[discord.Member] = None) -> None:
        await self.show(interaction, member or interaction.user)

    async def from_menu(self, interaction: discord.Interaction, member: discord.Member) -> None:
        await self.show(interaction, member)

    async def show(self, interaction: discord.Interaction, member: discord.Member) -> None:
        if interaction.channel_id != ids.BOT_COMMANDS_CHANNEL_ID:
            return await interaction.response.send_message(
                f"Use this in <#{ids.BOT_COMMANDS_CHANNEL_ID}>.", ephemeral=True
            )
        if not isinstance(member, discord.Member) or member.bot:
            return await interaction.response.send_message("They don't have a profile. 🐾", ephemeral=True)

        await interaction.response.defer(thinking=True)
        embed = discord.Embed(
            title=discord.utils.escape_markdown(member.display_name),
            colour=member.colour if member.colour.value else COLOUR,
        )
        embed.set_thumbnail(url=member.display_avatar.url)
        pronouns, server = self._roles(member)
        embed.add_field(name="Pronouns", value=pronouns or "Not set")
        if server:
            embed.add_field(name="Server", value=server)
        if member.joined_at:
            embed.add_field(name="Here since", value=discord.utils.format_dt(member.joined_at, "D"))

        pets, pet_picture = await self._pets(member)
        if pets:
            embed.add_field(name="Pets", value=pets, inline=False)

        name, card = await self._character(member)
        embed.add_field(
            name="Character", inline=False,
            value=name or "Not registered. `!register <name> <server>` adds one.",
        )
        picture = card or pet_picture
        if picture is not None:
            embed.set_image(url=f"attachment://{picture.filename}")
        await interaction.followup.send(
            embed=embed, file=picture or discord.utils.MISSING,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @staticmethod
    def _roles(member: discord.Member) -> tuple[str, str]:
        from cogs import onboarding  # noqa: PLC0415

        mine = {r.id for r in member.roles}
        pronouns = [label for label, rid in onboarding.PRONOUN_ROLES if rid in mine]
        servers = [label for label, rid in onboarding.server_roles() if rid in mine]
        return ", ".join(pronouns), ", ".join(servers)

    @staticmethod
    async def _pets(member: discord.Member) -> tuple[str, Optional[discord.File]]:
        """Their pets' names, and the first one's photo."""
        try:
            from petcare import pet_registry  # noqa: PLC0415

            everyone = await asyncio.to_thread(pet_registry.all_pets, member.guild.id)
            mine = [p for p in everyone if p.owner_id == member.id]
            if not mine:
                return "", None
            raw = await asyncio.to_thread(pet_registry.image_bytes, mine[0])
            names = ", ".join(discord.utils.escape_markdown(p.name) for p in mine)
            return names[:1000], discord.File(io.BytesIO(raw), filename="pet.png") if raw else None
        except Exception:
            log.exception("could not read the pets for a profile")
            return "", None

    async def _character(self, member: discord.Member) -> tuple[str, Optional[discord.File]]:
        """Their character's name and world, and the drawn card if the Lodestone answers."""
        cards = storage.load_json(storage.DATA_DIR / "member_cards.json", default={})
        entry = cards.get(str(member.guild.id), {}).get(str(member.id))
        if not entry:
            return "", None
        name = f"{entry['char_name']} ({entry['world']})"
        cog = self.bot.get_cog("MemberCards")
        try:
            found = await cog._profile(entry["char_id"]) if cog else None
            if found:
                return name, await cog._card_file(found)
        except Exception:
            log.exception("could not draw the character for a profile")
        return f"{name}\n*The Lodestone isn't answering, so there's no card right now.*", None


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Profile(bot))
