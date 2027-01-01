# cogs/support_tickets.py
# -*- coding: utf-8 -*-
"""Support tickets: a button in a channel, and the talk that follows in DMs.

A ticket lives on the website, where staff read and answer it. What a member
writes goes there with its files, and what staff answer comes back as a job for
`website.py` and is sent by `deliver`. Every message sent about a ticket is
remembered, so that a reply to one can be told from anything else said here.
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
from typing import Any, Optional

import discord
from discord.ext import commands

from cogs import _site
from cogs._site import Oops
from common import ids, settings, storage

log = logging.getLogger("cozy.tickets")

STATE_PATH = storage.DATA_DIR / "support_tickets.json"
MOST_REMEMBERED = 4000
MOST_FILE = 25 * 1024 * 1024
COLOUR = discord.Colour(0xE0708A)
HINT_EVERY = 6 * 60 * 60
HOW = "**right-click this message and pick Reply** (on a phone, press and hold it, then Reply)"
NOT_YET = "Tickets aren't open yet. Message a mod instead."


def _state() -> dict[str, Any]:
    held = storage.load_json(STATE_PATH, default={})
    return {"panel": {}, "sent": {}, **(held if isinstance(held, dict) else {})}


def panel() -> discord.Embed:
    return discord.Embed(
        title="Need something from staff?", colour=COLOUR,
        description=(
            "Suggestions, questions, a problem with somebody, or anything else. "
            "Press the button and tell us, and add files if you have any.\n\n"
            "Only staff can read it. Mittens brings you their answer in your DMs."
        ),
    )


def card(num: Any, title: str, text: str) -> discord.Embed:
    embed = discord.Embed(description=text[:4096], colour=COLOUR)
    embed.set_author(name=f"COZY-{num} · {title}"[:256])
    return embed


class TicketModal(discord.ui.Modal):
    def __init__(self, cog: "SupportTickets") -> None:
        super().__init__(title="Open a ticket", timeout=60 * 60)
        self.cog = cog
        self.subject = discord.ui.TextInput(max_length=100, placeholder="A few words")
        self.body = discord.ui.TextInput(max_length=4000, style=discord.TextStyle.paragraph)
        self.files = discord.ui.FileUpload(min_values=0, max_values=5, required=False)
        self.add_item(discord.ui.Label(text="What's it about?", component=self.subject))
        self.add_item(discord.ui.Label(text="Tell us more", description="Only staff can read this.", component=self.body))
        self.add_item(discord.ui.Label(text="Files", description="Screenshots or anything else, if you have any.", component=self.files))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        user = interaction.user
        try:
            made, lost = await self.cog.hand_over(
                interaction.id, user, text=self.body.value, title=self.subject.value, files=list(self.files.values),
            )
        except Oops as exc:
            # What they wrote comes back, or it would be gone with the pop-up.
            await interaction.followup.send(
                f"❌ {exc} Nothing was sent. This is what you wrote:\n>>> {self.body.value[:1700]}",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        num = made["num"]
        said = f"✅ Your ticket is in. It's **COZY-{num}**, and only staff can see it."
        try:
            await self.cog.tell(user, made["key"], card(
                num, self.subject.value, "We got your ticket. Staff will answer you right here.\n\n"
                f"To add something, {HOW}. It goes on your ticket.",
            ))
            said += " Staff will answer in your DMs."
        except discord.HTTPException:
            said += "\n⚠️ Your DMs are closed, so staff can't answer you there. Allow messages from this server to get their reply."
        await interaction.followup.send(said + lost, ephemeral=True)
        await self.cog.tell_staff(num)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("the ticket pop-up failed", exc_info=error)
        try:
            await interaction.followup.send(
                "❌ Something went wrong, so I can't say if it went through. Tell staff if you hear nothing.", ephemeral=True)
        except discord.HTTPException:
            pass


class PanelView(discord.ui.View):
    def __init__(self, cog: "SupportTickets") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Open a ticket", emoji="🎫", style=discord.ButtonStyle.primary, custom_id="cozy:ticket:open")
    async def start(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if not _site.TOKEN:
            await interaction.response.send_message(NOT_YET, ephemeral=True)
            return
        await interaction.response.send_modal(TicketModal(self.cog))


class SupportTickets(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.site = _site.Website()
        self._lock = asyncio.Lock()
        self._hinted: dict[int, float] = {}
        self._boot_task: Optional[asyncio.Task] = None

    async def cog_load(self) -> None:
        self.bot.add_view(PanelView(self))
        self._boot_task = asyncio.create_task(self._boot())

    async def cog_unload(self) -> None:
        if self._boot_task is not None:
            self._boot_task.cancel()
        await self.site.close()

    # ── the button ────────────────────────────────────────────────────────

    async def _boot(self) -> None:
        await self.bot.wait_until_ready()
        if not _site.TOKEN:
            log.info("COZY_PANEL_TOKEN isn't set, so the ticket button isn't posted")
            return
        try:
            guild, held = self.bot.get_guild(ids.GUILD_ID), _state()["panel"]
            channel = guild.get_channel(settings.channel_id("tickets")) if guild else None
            if channel is not None and held.get("channel") == channel.id:
                try:
                    await channel.fetch_message(int(held.get("message") or 0))
                    return
                except discord.NotFound:
                    pass
            await self.post_button()
        except Oops as exc:
            log.error("the ticket button isn't up: %s", exc)
        except Exception:
            log.exception("could not put the ticket button up")

    async def post_button(self) -> str:
        """Posts it in the channel picked for it, and takes the last one down."""
        guild = self.bot.get_guild(ids.GUILD_ID)
        setting = next(c for c in settings.CHANNELS if c.key == "tickets")
        channel = guild.get_channel(settings.channel_id("tickets")) if guild else None
        problem = settings.problem_with(setting, channel)
        if problem:
            raise Oops(problem)
        async with self._lock:
            state = _state()
            if storage.is_unreadable(STATE_PATH):
                raise Oops("I can't read what I know about tickets, so I left the button alone.")
            old = state["panel"]
            message = await channel.send(embed=panel(), view=PanelView(self))
            state["panel"] = {"channel": channel.id, "message": message.id}
            if not storage.save_json(STATE_PATH, state):
                await message.delete()
                raise Oops("I couldn't save that, so nothing changed.")
            before = guild.get_channel(old.get("channel") or 0)
            if before is not None:
                try:
                    await before.get_partial_message(int(old.get("message") or 0)).delete()
                except discord.HTTPException:
                    pass
        return f"The button is posted in #{channel.name}."

    async def tell_staff(self, num: Any) -> None:
        """A line for staff, with none of what the member wrote in it."""
        guild = self.bot.get_guild(ids.GUILD_ID)
        setting = next(c for c in settings.CHANNELS if c.key == "reports")
        channel = guild.get_channel(settings.channel_id("reports")) if guild else None
        if settings.problem_with(setting, channel):
            return
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Open it", url=_site.ticket_link(num)))
        try:
            await channel.send("🎫 1 support ticket received.", view=view)
        except discord.HTTPException:
            log.warning("could not tell staff about a ticket", exc_info=True)

    # ── to the website ────────────────────────────────────────────────────

    async def hand_over(
        self, ref: int, user: Any, *, text: str, title: str = "", files: list[Any], to: str = "",
    ) -> tuple[dict[str, Any], str]:
        """What the website made of it, and a line on any file left behind."""
        sent, lost = [], []
        for file in files[:10]:
            if file.size > MOST_FILE:
                lost.append(file.filename)
                continue
            try:
                sent.append((await self.site.post(
                    "ticket/file", data=await file.read(), params={"name": file.filename, "type": file.content_type or ""},
                ))["id"])
            except (Oops, discord.HTTPException):
                lost.append(file.filename)
        if lost and not sent and not text.strip():
            raise Oops("That file couldn't be sent. It can be 25 MB at most.")
        made = await self.site.post("ticket", json={
            "ref": str(ref), "who": str(user.id), "name": user.display_name, "title": title, "text": text, "files": sent, "to": to,
        })
        names = discord.utils.escape_markdown(", ".join(lost))
        return made, f"\n⚠️ These didn't go through: {names}. A file can be 25 MB at most." if lost else ""

    # ── to them, and back ─────────────────────────────────────────────────

    async def attached(self, given: Any) -> list[discord.File]:
        """What staff put with a message, fetched from the website."""
        return [
            discord.File(io.BytesIO(await self.site.fetch("ticket/file", str(one["id"]))), filename=str(one.get("name") or "file"))
            for one in (given if isinstance(given, list) else [])
        ]

    async def tell(self, user: Any, key: str, embed: discord.Embed, files: Any = ()) -> None:
        message = await user.send(embed=embed, **({"files": files} if files else {}))
        async with self._lock:
            state = _state()
            state["sent"][str(message.id)] = key
            state["sent"] = dict(list(state["sent"].items())[-MOST_REMEMBERED:])
            if not storage.save_json(STATE_PATH, state):
                log.error("a ticket message couldn't be remembered, so a reply to it won't reach staff")

    async def deliver(self, guild: Any, job: dict[str, Any]) -> str:
        """Staff's answer, or that the ticket is closed."""
        member = guild.get_member(_site.number(job.get("who")))
        if member is None:
            raise Oops("They aren't in the server any more.")
        if job.get("closed"):
            text = f"Staff closed this ticket.\n\nStill need help with it? To open it again, {HOW}."
        else:
            text = f"{job.get('text', '')}\n\nTo answer, {HOW}. Staff can't see it if you just type here."
        files = await self.attached(job.get("attached"))
        try:
            await self.tell(member, str(job["key"]), card(job.get("num"), str(job.get("title", "")), text), files)
        except discord.Forbidden:
            raise Oops("Their DMs are closed.") from None
        return f"{member.display_name} was told it's closed." if job.get("closed") else f"Sent to {member.display_name}."

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is not None or message.author.bot or not _site.TOKEN:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        sent = _state()["sent"]
        key = sent.get(str(message.reference.message_id)) if message.reference else None
        if key is None:
            await self._hint(message, sent)
            return
        try:
            made, lost = await self.hand_over(
                message.id, message.author, text=message.content, files=list(message.attachments), to=key,
            )
        except Oops as exc:
            await message.reply(f"❌ {exc}", mention_author=False)
            return
        if made.get("again"):
            await self.tell(message.author, made["key"], card(
                made["num"], "Open again", "That ticket was closed, so I opened a new one with everything from it. "
                "Staff will answer you here." + lost,
            ))
            await self.tell_staff(made["num"])
            return
        await message.add_reaction("✅")
        if lost:
            await message.reply(lost.strip(), mention_author=False)

    async def _hint(self, message: discord.Message, sent: dict[str, str]) -> None:
        """Somebody with a ticket who typed instead of replying would think that
        staff had it."""
        last = self._hinted.get(message.author.id, 0.0)
        if not sent or time.time() - last < HINT_EVERY:
            return
        async for old in message.channel.history(limit=50):
            if str(old.id) in sent:
                self._hinted[message.author.id] = time.time()
                await message.reply(
                    "Staff can't see this. If it's about your ticket, right-click my message about it and pick "
                    "**Reply** (on a phone, press and hold it, then Reply). I'll pass it on.",
                    mention_author=False,
                )
                return


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SupportTickets(bot))
