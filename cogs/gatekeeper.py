# -*- coding: utf-8 -*-
"""
Gatekeeper Cog — Landing Zone ✅ -> role grant

• /setup_gate — posts (or re-posts) the landing-zone message and seeds ✅
• on_raw_reaction_add — when a user reacts ✅ in landing-zone:
      -> add member role
      -> remove Fresh Meat
"""

import logging

from typing import Optional

import discord

from common import ids
from discord.ext import commands
from discord import app_commands

LOG = logging.getLogger(__name__)

# ── IDs ─────────────────────────────────────────
GUILD_ID             = ids.GUILD_ID
LANDING_ZONE_ID      = 1428313417244213298
FRESH_MEAT_ID        = ids.FRESH_MEAT_ROLE_ID
COZY_GREMLINS_ID     = ids.COZY_GREMLINS_ROLE_ID

ANNOUNCE_CHANNEL_ID  = 1440723935220994048

# By ID, not name: a role anyone could create and call "Ghoul" shouldn't open this.
MAMA_CAT_ROLE_ID   = ids.MAMA_CAT_ROLE_ID
GHOUL_ROLE_ID      = ids.GHOUL_ROLE_ID

ACCEPT_EMOJIS = {"✅", "☑️", "✔️"}

GATE_TITLE = "Welcome to Cozy Together"
GATE_TEXT = (
    "Read **da-rulez** and then react with ✅ here to enter.\n\n"
    "**You’ll be granted the member role and _Fresh Meat_ will be removed.**\n"
    "If you change your mind later, ask a mod."
)

# ──────────────────────────────────────────────
def _member_has_power(member: discord.Member) -> bool:
    ids = {r.id for r in member.roles}
    return (
        MAMA_CAT_ROLE_ID in ids
        or GHOUL_ROLE_ID in ids
        or member.guild_permissions.administrator
    )

# ──────────────────────────────────────────────
async def post_gate(guild: discord.Guild) -> Optional[discord.TextChannel]:
    """Put a fresh gate in the landing zone and clear the ones above it.

    A module-level function rather than a method because the staff panel posts
    this and the get-roles menus with one button, and that button is one command
    in `onboarding.py` — reaching a cog instance across cogs to do it would tie
    the two together for no gain. Returns the channel it posted in, or None.

    Old gates are swept rather than left: two gate messages in a landing zone is
    two sets of people reacting to the one that is no longer watched. Matched by
    title, so it catches gates from before a restart as well.
    """
    channel = guild.get_channel(LANDING_ZONE_ID)
    if not isinstance(channel, discord.TextChannel):
        return None

    embed = discord.Embed(title=GATE_TITLE, description=GATE_TEXT, color=0x2ecc71)
    embed.set_footer(text="React with ✅ below")

    msg = await channel.send(embed=embed)
    try:
        await msg.add_reaction("✅")
    except Exception:
        LOG.debug("could not add the gate reaction", exc_info=True)

    me = guild.me
    if me is not None and channel.permissions_for(me).manage_messages:
        try:
            async for old in channel.history(limit=50):
                if old.id == msg.id or old.author.id != guild.me.id:
                    continue
                if old.embeds and (old.embeds[0].title or "") == GATE_TITLE:
                    await old.delete()
        except Exception:
            LOG.debug("could not clear the old gate", exc_info=True)
    return channel


class Gatekeeper(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ────────────── JOIN (embed + avatar) ──────────────
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot or member.guild.id != GUILD_ID:
            return

        ch = member.guild.get_channel(ANNOUNCE_CHANNEL_ID)
        if not isinstance(ch, discord.TextChannel):
            return

        num = member.guild.member_count or 0

        embed = discord.Embed(
            title=member.display_name,
            description=(
                f"**Welcome, {member.mention}! ✨**\n\n"
                f"You are member **#{num}** to join\n"
                f"Make yourself at home and get cozy."
            ),
            color=discord.Color.blurple(),
        )
        embed.set_footer(text="Cozy Together")

        # ✅ avatar thumbnail
        embed.set_thumbnail(url=member.display_avatar.url)

        try:
            await ch.send(embed=embed)
        except Exception:
            LOG.exception("Failed to send join announcement for member %s", member.id)

    # ────────────── LEAVE (embed, no mention) ──────────────
    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        try:
            if not member.guild or member.guild.id != GUILD_ID:
                return
            if getattr(member, "bot", False):
                return
        except Exception:
            return

        ch = member.guild.get_channel(ANNOUNCE_CHANNEL_ID)
        if not isinstance(ch, discord.TextChannel):
            return

        name = getattr(member, "display_name", None) or getattr(member, "name", "Someone")

        embed = discord.Embed(
            title=name,
            description=f"**{name} left the server**",
            color=discord.Color.blurple(),
        )
        embed.set_footer(text="Cozy Together")

        # ✅ avatar thumbnail (same as the join embed)
        avatar = getattr(member, "display_avatar", None)
        if avatar is not None:
            embed.set_thumbnail(url=avatar.url)

        try:
            await ch.send(embed=embed)
        except Exception:
            LOG.exception("Failed to send leave announcement for member %s", member)

    # ────────────── /setup_gate ──────────────
    @app_commands.command(name="setup_gate", description="Recreate the landing-zone gate message with ✅.")
    async def setup_gate(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("Guild-only command.", ephemeral=True)

        if not _member_has_power(interaction.user):
            return await interaction.response.send_message("You don’t have paws for this. 🐾", ephemeral=True)

        try:
            await interaction.response.defer(ephemeral=True, thinking=False)
        except discord.InteractionResponded:
            pass

        channel = await post_gate(interaction.guild)
        if channel is None:
            return await interaction.followup.send(
                "Landing-zone channel not found.", ephemeral=True
            )
        await interaction.followup.send(
            f"Gate message posted in {channel.mention}.", ephemeral=True
        )

    # ────────────── REACTION GATE ──────────────
    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id != GUILD_ID or payload.channel_id != LANDING_ZONE_ID:
            return

        if str(payload.emoji) not in ACCEPT_EMOJIS:
            return

        if payload.user_id == self.bot.user.id:
            return

        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return

        member = guild.get_member(payload.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(payload.user_id)
            except Exception:
                return

        if member.bot:
            return

        cozy = guild.get_role(COZY_GREMLINS_ID)
        fresh = guild.get_role(FRESH_MEAT_ID)
        if not cozy:
            return

        me = guild.me
        if not me or not me.guild_permissions.manage_roles or me.top_role <= cozy:
            return

        # The new role first: if anything fails, they still hold the old one.
        try:
            if cozy not in member.roles:
                await member.add_roles(cozy, reason="Accepted rules ✅ (gate)")
            if fresh and fresh in member.roles:
                await member.remove_roles(fresh, reason="Accepted rules ✅ (gate)")
        except Exception:
            LOG.exception("gate: could not swap roles for member %s", member.id)

# ──────────────────────────────────────────────
async def setup(bot: commands.Bot):
    await bot.add_cog(Gatekeeper(bot))