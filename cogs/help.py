# cogs/help.py
# -*- coding: utf-8 -*-
"""`/help` — what a member can actually do.

The bot has ~34 commands across 17 cogs and, before this, no way to see any of
them. The presence line advertised `/help` (bot.py) while the only thing that
answered was discord.py's default `!help`, which lists the five prefix commands
— ping, fixtest, register, whoami — and none of the slash ones. A
new member ran the advertised command and concluded the bot did nearly nothing.

Two rules shape what's in here:

1. **Only what the caller can use.** Roughly two thirds of the commands are
   gated to mods, admins, or the bot owner. Listing those teaches members the
   bot is mostly off-limits and invites refusals. `/shame` and `/event` are
   role-gated rather than permission-gated, so they're decided per-caller
   against the same role IDs their own cogs check.
2. **The commands aren't the whole bot.** The birthday posts, the link
   fixing and the reaction roles have no command at all, so no command
   list would ever reveal them. They get their own section.

The gates elsewhere are inline `if` checks inside command bodies rather than
decorators, so they can't be introspected — this list is hand-maintained and
will drift when commands are added. Keep it in step.
"""
from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

# From common/ids rather than from the cogs, so one broken cog doesn't take
# /help down with it. The three channels below belong to one cog each; keep them
# in step (scripts/check_bot.py compares them).
from common import permissions
from common.ids import BOT_COMMANDS_CHANNEL_ID, PANEL_CHANNEL_ID

GET_ROLES_CHANNEL_ID = 1426292897321455779
PET_CARE_CHANNEL_ID = 1537820996390883440
PET_PHOTO_CHANNEL_ID = 1427657614061207724

# The bot-commands channel — the one !register and !whoami already live in.
HELP_CHANNEL_ID = BOT_COMMANDS_CHANNEL_ID


class Help(commands.Cog):
    """One command, one ephemeral answer."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _build(self, user: discord.abc.User) -> discord.Embed:
        embed = discord.Embed(
            title="What Mittens can do for you",
            description=(
                "Everything below is yours to use. She keeps the rest to herself.\n"
                "This message is only visible to you."
            ),
            colour=discord.Color.blurple(),
        )

        embed.add_field(
            name="🐾 Pets",
            value=(
                f"The panel in <#{PET_CARE_CHANNEL_ID}> is the main way in — the dex, "
                "your own pets, and ➕ **Add a pet**, which asks for the photo and "
                "the bio over two quick steps.\n"
                "`/pet add` — the same thing as a command\n"
                "`/pet list` — every pet in the server\n"
                "`/pet remove` — remove one of yours\n"
                f"Right-click a photo in <#{PET_PHOTO_CHANNEL_ID}> → **Apps** → "
                "**Pet photo** to put it in your pet's album"
            ),
            inline=False,
        )

        embed.add_field(
            name="🎂 Birthdays",
            value="`/birthday set` — tell her the day, and she'll say so on the morning.\n"
                  "`/birthday forget` — take it back out",
            inline=False,
        )

        embed.add_field(
            name="⚔️ FFXIV",
            value=(
                "`/resets next` — when the daily and weekly resets land\n"
                "`!register` — link your Lodestone character and get a card\n"
                "`!whoami` — show your card again\n"
                "`/profile` — someone's character, pets and pronouns on one card\n"
                "*(those last two start with `!`, not `/`)*"
            ),
            inline=False,
        )

        fun = [
            "`/ship` — ship two members. Leave a name out and Mittens picks for you",
            "`/shippet` — ship a pet with a member, or with another pet",
            "`/ship_optout` — keep yourself out of the shipping, or come back in",
        ]
        if permissions.can_shame(user):
            fun.append("`/shame` — send a message link to the wall of shame")
        embed.add_field(name="💞 Fun", value="\n".join(fun), inline=False)

        if permissions.can_run_events(user):
            embed.add_field(
                name="🗓️ Events",
                value=(
                    "`/event` — create a scheduled event, a forum thread for it, "
                    "and the announcement, in one go.\n"
                    "`/event_edit` — change the name, time or description\n"
                    "`/event_cancel` — call it off\n"
                    "`/event_repeat` — copy it to the next few weeks"
                ),
                inline=False,
            )

        # Staff only, and only a pointer: the panel explains itself once it's
        # open, and the whole reason it exists is that nobody should have to
        # read a list of twenty staff commands anywhere.
        if permissions.may_open_panel(user):
            embed.add_field(
                name="😾 Staff",
                value=(
                    f"The panel in <#{PANEL_CHANNEL_ID}> holds every staff command "
                    "there is — moderation, the pets, his face. "
                    "`/adminpanel` puts it back if it goes missing."
                ),
                inline=False,
            )

        embed.add_field(
            name="✨ …and things she does unasked",
            value=(
                "• Birthday announcements, on the day.\n"
                "• FFXIV reset reminders, daily and weekly.\n"
                "• X, Twitter and Instagram links reposted so the embeds actually work.\n"
                f"• Reaction roles in <#{GET_ROLES_CHANNEL_ID}> — pronouns, DMs, and pings.\n"
                "• Status ideas, now and then: staff can have recent public chat sent to "
                "OpenAI to suggest what she says. `/status_optout` leaves yours out.\n"
                "• Max-level posts for registered characters, once a week at most. "
                "`/levelup_optout` leaves yours out."
            ),
            inline=False,
        )

        embed.add_field(
            name="🚩 Something wrong?",
            value="Right-click a message → **Apps** → **Report to staff**. Only staff see it.",
            inline=False,
        )

        embed.set_footer(text="Ask a mod if something here refuses you 🐾")
        return embed

    @app_commands.command(name="help", description="What Mittens can do for you 🐾")
    @app_commands.guild_only()
    async def help_cmd(self, interaction: discord.Interaction) -> None:
        if interaction.channel is None or interaction.channel.id != HELP_CHANNEL_ID:
            return await interaction.response.send_message(
                f"Use this in <#{HELP_CHANNEL_ID}>. Mittens is very strict and deeply annoying.",
                ephemeral=True,
            )

        await interaction.response.send_message(
            embed=self._build(interaction.user), ephemeral=True
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Help(bot))
