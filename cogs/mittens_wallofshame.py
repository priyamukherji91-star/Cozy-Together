# -*- coding: utf-8 -*-
import io
import logging
import re
import textwrap
import discord

from common import lines, permissions
from discord.ext import commands
from discord import app_commands

# ── CONFIG ─────────────────────────────────────────────────────────
WALL_CHANNEL_ID = 1426306248042614906   # wall-of-shame
WALL_CHANNEL_NAME = "wall-of-shame"     # fallback by name

LOG = logging.getLogger(__name__)

MAX_PICTURE_BYTES = 8 * 1024 * 1024
PICTURE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
ADULT = "That's from an age-restricted channel, so it stays there. 🐾"

# ── FOOTER LINES (Mittens’ judgments) ───────────────────────────────
MITTENS_TAUNTS: tuple[str, ...] = lines.register(
    "shame.taunts",
    "Wall of shame footers",
    [
        # Playfully menacing
        "Next time, try using your brain before your keyboard.",
        "Mittens has judged your message. Verdict: cringe.",
        "You’ve been scratched into history.",
        "The cat saw. The cat disapproved.",
        "Confiscated by order of Mittens.",
        "One meow closer to shame.",
        "Mittens found this too funny not to share.",
        "Shame fur you, pride for Mittens.",
        "You post; Mittens exposes.",
        "Mittens knocked this message off the table.",
    
        # Mock-serious
        "Recorded in the Annals of Embarrassment.",
        "Another case closed in the Court of Mittens.",
        "The defendant: guilty of posting that.",
        "Officially documented by the Menace herself.",
        "The jury of cats did not approve.",
        "Filed under: what were you thinking.",
        "Judgment delivered. Sentence: eternal meowmockery.",
    
        # Meme / sass
        "Bro thought this was a good idea 💀",
        "You posted that?",
        "Instant regret. Courtesy of Mittens.",
        "Caught lacking in 4K.",
        "Shame speedrun completed.",
        "Mittens clipped this for evidence.",
        "Should’ve stayed in drafts.",
        "The audacity is purring.",
    ],
    where="the footer under a shamed message",
)

MESSAGE_LINK_RE = re.compile(
    r"https?://(?:ptb\.|canary\.)?discord(?:app)?\.com/channels/\d+/(\d+)/(\d+)"
)

# ── HELPERS ────────────────────────────────────────────────────────
def can_read(member: discord.Member, channel: discord.TextChannel | discord.Thread) -> bool:
    """Whether the member can already see this channel's messages.

    The bot can read far more than most members, so without this a link to a
    staff channel would copy the message onto the public wall.
    """
    perms = channel.permissions_for(member)
    if not (perms.view_channel and perms.read_message_history):
        return False
    if isinstance(channel, discord.Thread) and channel.is_private():
        return perms.manage_threads or any(m.id == member.id for m in channel.members)
    return True

def pick_wall_channel(guild: discord.Guild) -> discord.TextChannel | None:
    """Find wall-of-shame channel by ID or name."""
    ch = guild.get_channel(WALL_CHANNEL_ID)
    if isinstance(ch, discord.TextChannel):
        return ch
    for c in guild.text_channels:
        if c.name == WALL_CHANNEL_NAME:
            return c
    return None

def emphasize_block(text: str) -> str:
    """Pretty code-block style quote."""
    trimmed = textwrap.shorten(text, width=1800, placeholder=" …")
    return f"```\n{trimmed}\n```"

def random_taunt(name: str | None = None) -> str:
    return lines.pick("shame.taunts").replace("{name}", name or "this one")

def build_embed(msg: discord.Message, footer_text: str, reporter_name: str | None = None) -> discord.Embed:
    desc_parts = []
    if msg.content:
        desc_parts.append(emphasize_block(msg.content))
    if msg.attachments:
        files_list = ", ".join(a.filename for a in msg.attachments[:3])
        if len(msg.attachments) > 3:
            files_list += f" (+{len(msg.attachments)-3} more)"
        desc_parts.append(f"*Attachments:* {files_list}")

    e = discord.Embed(
        title="🐾 Mittens’ Evidence Locker",
        description="\n".join(desc_parts) if desc_parts else "*No text content.*",
        color=discord.Color.purple(),
        timestamp=msg.created_at,
    )
    e.add_field(name="Suspect", value=msg.author.display_name, inline=True)
    e.add_field(name="Channel", value=msg.channel.mention, inline=True)
    if reporter_name:
        e.add_field(name="Reporter", value=reporter_name, inline=True)
    e.add_field(name="Jump", value=f"[Go to message]({msg.jump_url})", inline=False)

    e.set_footer(text=footer_text)
    if msg.author.display_avatar:
        e.set_thumbnail(url=msg.author.display_avatar.url)
    return e

async def send_to_wall(
    guild: discord.Guild,
    target: discord.Message,
    custom_footer: str | None = None,
    reporter_name: str | None = None,
    ping_user: bool = True,
):
    """Send the selected message to #wall-of-shame."""
    channel = pick_wall_channel(guild)
    if not channel:
        raise RuntimeError(f"Can't find #{WALL_CHANNEL_NAME}. Check WALL_CHANNEL_ID.")
    footer = (custom_footer or random_taunt(target.author.display_name)).strip()
    embed = build_embed(target, footer, reporter_name=reporter_name)

    picture = await _picture(target)
    if picture is not None:
        embed.set_image(url=f"attachment://{picture.filename}")

    view = discord.ui.View(timeout=None)
    view.add_item(TakeDownButton())
    await channel.send(
        content=target.author.mention if ping_user else target.author.display_name,
        embed=embed,
        view=view,
        file=picture or discord.utils.MISSING,
        allowed_mentions=discord.AllowedMentions(
            everyone=False, users=ping_user, roles=False, replied_user=False
        ),
    )

async def _picture(msg: discord.Message) -> discord.File | None:
    """The message's first picture, copied: Discord's links to it expire."""
    for a in msg.attachments:
        kind = (a.content_type or "").split(";")[0]
        if kind in PICTURE_TYPES and not a.is_spoiler() and a.size <= MAX_PICTURE_BYTES:
            try:
                return discord.File(io.BytesIO(await a.read()), filename=f"evidence.{PICTURE_TYPES[kind]}")
            except discord.HTTPException:
                LOG.warning("could not copy a picture to the wall", exc_info=True)
                return None
    return None

def is_adult(channel) -> bool:
    """Age-restricted, so it can't be copied to a wall everyone can see."""
    try:
        return bool(channel.is_nsfw())
    except (AttributeError, discord.ClientException):
        return False

class TakeDownButton(
    discord.ui.DynamicItem[discord.ui.Button], template=r"cozywall:takedown"
):
    """Staff only. Dynamic, so it still works on old posts after a restart."""

    def __init__(self) -> None:
        super().__init__(discord.ui.Button(
            label="Take down", emoji="🗑️", style=discord.ButtonStyle.secondary,
            custom_id="cozywall:takedown",
        ))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):  # noqa: ANN001, ARG003
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        if not permissions.is_staff(interaction.user):
            return await interaction.response.send_message(
                "Only staff can take these down. Ask one nicely. 🐾", ephemeral=True
            )
        await interaction.response.defer()
        LOG.info("wall post %s taken down by %s", interaction.message.id, interaction.user.id)
        await interaction.message.delete()

async def _answer(interaction: discord.Interaction, text: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)

# ── CONTEXT MENU ──────────────────────────────────────────────────
@app_commands.context_menu(name="Send to Wall")
async def send_to_wall_ctx(interaction: discord.Interaction, message: discord.Message):
    """Right-click → Apps → Send to Wall (guild only)."""
    if interaction.guild is None:
        return await interaction.response.send_message("Guild only.", ephemeral=True)

    member = interaction.user
    if not isinstance(member, discord.Member) or not permissions.can_shame(member):
        return await interaction.response.send_message(
            "Fresh Meat can’t send to the Wall 🐾", ephemeral=True
        )

    if is_adult(message.channel):
        return await interaction.response.send_message(ADULT, ephemeral=True)

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        await send_to_wall(
            interaction.guild,
            message,
            reporter_name=interaction.user.display_name,
            ping_user=True,
        )
        await _answer(interaction, "Sent to the Wall 🐾")
    except Exception as e:
        LOG.exception("could not post to the wall")
        await _answer(interaction, f"Couldn’t send it: `{e}`")

# ── COG WITH SLASH COMMAND ─────────────────────────────────────────
class MittensWallSlash(commands.Cog):
    """Slash helper to send a message link to Mittens’ Evidence Locker."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="shame",
        description="Send a message link to #wall-of-shame (optionally ping the author)."
    )
    @app_commands.describe(
        link="Paste a Discord message link",
        taunt="Optional custom footer (otherwise Mittens picks one).",
        ping="Ping the user? (default: true)"
    )
    async def shame_slash(
        self,
        interaction: discord.Interaction,
        link: str,
        taunt: str | None = None,
        ping: bool = True
    ):
        if interaction.guild is None:
            return await interaction.response.send_message("Guild only.", ephemeral=True)

        member = interaction.user
        if not isinstance(member, discord.Member) or not permissions.can_shame(member):
            return await interaction.response.send_message(
                "Fresh Meat can’t send to the Wall 🐾", ephemeral=True
            )

        m = MESSAGE_LINK_RE.search(link)
        if not m:
            return await interaction.response.send_message(
                "That doesn’t look like a message link.", ephemeral=True
            )

        try:
            channel_id = int(m.group(1)); message_id = int(m.group(2))
            ch = interaction.guild.get_channel(channel_id)
            if not isinstance(ch, (discord.TextChannel, discord.Thread)):
                return await interaction.response.send_message("Can't access that channel.", ephemeral=True)
            if not can_read(member, ch):
                return await interaction.response.send_message("Couldn't fetch that message.", ephemeral=True)
            if is_adult(ch):
                return await interaction.response.send_message(ADULT, ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            target = await ch.fetch_message(message_id)
        except Exception:
            return await _answer(interaction, "Couldn't fetch that message.")

        try:
            footer = (taunt or random_taunt(target.author.display_name))
            await send_to_wall(
                interaction.guild,
                target,
                custom_footer=footer,
                reporter_name=interaction.user.display_name,
                ping_user=ping,
            )
            await _answer(interaction, "Sent to the Wall 🐾")
        except Exception as e:
            LOG.exception("could not post to the wall")
            await _answer(interaction, f"Couldn’t send it: `{e}`")

async def setup(bot: commands.Bot):
    # Load cog & add context menu
    await bot.add_cog(MittensWallSlash(bot))
    bot.add_dynamic_items(TakeDownButton)
    bot.tree.add_command(send_to_wall_ctx)
