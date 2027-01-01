# cogs/events.py
# -*- coding: utf-8 -*-
"""
/event — one command to create a tied-together event.

UX: `/event` has exactly ONE option — an optional IMAGE attachment. After you
(optionally) drop an image, a popup form (modal) asks for name, date, time,
description and an optional duration. If no image is attached, the form opens
straight away. On submit the bot:
  1. Creates a native Discord Scheduled Event (external type — a forum channel
     can't be a native event location, so we use EntityType.external), using the
     attached image as the cover if one was given (otherwise no cover).
  2. Creates a forum post/thread in the events forum for discussion.
  3. Edits the event so its location/description point at that thread.
  4. Posts an announcement in #general linking both.

Times are ALWAYS interpreted as UK local (Europe/London, auto GMT/BST) — every
member is UK-based, so there's no timezone picker. The time field is AM/PM only
(e.g. 7:30pm); 24-hour input is rejected.

Why the image is a command option and not in the form: Discord modals only hold
text inputs — they can't carry a file upload — so the image has to sit on the
slash command, and everything else lives in the popup.

Reminders (step 5) are deliberately NOT built here — they need restart-safe
persistence and live in a separate follow-up.

Call order (handles the chicken-and-egg cleanly):
  create event -> create forum thread (event link in opening post)
  -> event.edit() to add the thread link -> announce both in #general.

Tested against discord.py 2.4.x.
"""
from __future__ import annotations

import asyncio
import io
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.utils import MISSING

from common import ids, permissions, settings, storage
from common.ids import PANEL_CHANNEL_ID

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError  # py3.9+
except Exception:  # pragma: no cover - zoneinfo always present on Railway py3.11
    ZoneInfo = None  # type: ignore
    ZoneInfoNotFoundError = Exception  # type: ignore

LOG = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────
# CONFIG  (hardcoded constants, matching the existing cogs)
# ──────────────────────────────────────────────────────────────
GUILD_ID = ids.GUILD_ID
GENERAL_CHANNEL_ID = ids.GENERAL_CHANNEL_ID  # where the announcement is posted

# /event may only be invoked from this channel...
COMMAND_CHANNEL_ID = ids.ADMIN_COMMAND_CHANNEL_ID
# ...or from #general, which is where Event Managers run it: the admin channel is
# staff-only, so the role alone would otherwise grant a command with nowhere to
# use it. Nothing leaks by running it in public — every reply the invoker gets is
# ephemeral, and the only public message is the announcement, which is the point.
# The staff panel's button for this runs wherever the panel is posted, and an
# interaction can't be moved to another channel, so that channel counts too.
# Imported rather than copied: a second literal would silently disagree the
# day the panel moves.
COMMAND_CHANNEL_IDS = {COMMAND_CHANNEL_ID, GENERAL_CHANNEL_ID, PANEL_CHANNEL_ID}
# ...and only by members holding one of these roles. The third is Event Manager:
# it grants the event commands and nothing else — the staff panel keeps its own, narrower
# list in `admin_panel.STAFF_ROLE_IDS`, so this set widening can't open that door.

# Everyone is UK-based, so typed times are always UK local. "Europe/London" is the
# tz-database name for the UK zone; it auto-handles GMT/BST.
UK_TZ_NAME = "Europe/London"

# ── Reminders ─────────────────────────────────────────────────
# One reminder, fired 1 hour before the event starts. Restart-safe: the loop re-reads
# events from Discord each tick and records what it has sent in a JSON ledger on the
# Railway volume (same DATA_DIR the other cogs use), keyed by "event_id:offset_seconds".
STATE_PATH = storage.DATA_DIR / "events_reminders.json"

REMINDER_OFFSET = timedelta(hours=1)
REMINDER_OFFSET_KEY = str(int(REMINDER_OFFSET.total_seconds()))  # "3600"
# If the bot was offline past the 1-hour mark, only still fire within this grace window
# (the copy says "60 minutes", so firing much later would be a lie) — otherwise suppress.
REMINDER_CATCHUP_GRACE = timedelta(minutes=10)

# {event} = name, {event_link} = discord.com/events URL, {thread} = forum jump_url.
PUBLIC_REMINDER = (
    'Reminder: "{event}" begins in 60 minutes. I did the hard part. Showing up is '
    "*your* job. Bring Tuna and Dreamies. 🐾\n{event_link}\n{thread}"
)
DM_REMINDER = (
    'You clicked Interested, so this one\'s on you. "{event}" starts in 60 minutes — '
    "I did the hard part, showing up is *your* job. Bring Tuna and Dreamies. "
    "I'm watching. 🐾\n{event_link}\n{thread}"
)

DEFAULT_DURATION_MINUTES = 120  # external events require an end time; default start + 2h
MAX_DURATION_MINUTES = 60 * 24 * 7  # one week ceiling, just to catch typos

# Discord field limits we have to respect.
EVENT_NAME_MAX = 100
EVENT_DESC_MAX = 1000
EVENT_LOCATION_MAX = 100
THREAD_NAME_MAX = 100

THREAD_LINE = "\n\n💬 Discussion thread: "
MAX_REPEATS = 50      # Discord holds 100 events at once


# ──────────────────────────────────────────────────────────────
# Parsing helpers
# ──────────────────────────────────────────────────────────────
def _tz(tz_name: str) -> "ZoneInfo":
    if ZoneInfo is None:
        raise RuntimeError("zoneinfo is unavailable in this runtime.")
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:  # missing tz database in a slim container
        raise RuntimeError(
            "Timezone data is missing on the host. Add `tzdata` to requirements.txt."
        ) from exc


def _parse_date(date: str):
    try:
        return datetime.strptime(date.strip(), "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("Couldn't read that date. Use `YYYY-MM-DD`, e.g. `2026-06-20`.") from None


def _parse_time(time_str: str):
    """AM/PM only — e.g. 7:30pm, 7pm, 12:00am. (24-hour input is rejected.)"""
    raw = time_str.strip().lower().replace(" ", "")
    for fmt in ("%I:%M%p", "%I%p"):
        try:
            return datetime.strptime(raw, fmt).time()
        except ValueError:
            continue
    raise ValueError(
        "Couldn't read that time. Use AM/PM like `7:30pm` or `7pm`."
    )


def _parse_start_utc(date: str, time_str: str) -> datetime:
    """Combine date + time, read as UK local, and return a tz-aware UTC instant."""
    naive = datetime.combine(_parse_date(date), _parse_time(time_str))
    # Attach UK wall-clock zone, then convert to an absolute UTC instant.
    # (fold defaults to 0; the rare DST-transition ambiguity isn't worth a UI for here.)
    local = naive.replace(tzinfo=_tz(UK_TZ_NAME))
    return local.astimezone(timezone.utc)


def _parse_duration(raw: str) -> int:
    """Parse the optional duration field (minutes) from the modal."""
    raw = (raw or "").strip()
    if not raw:
        return DEFAULT_DURATION_MINUTES
    try:
        minutes = int(raw)
    except ValueError:
        raise ValueError("Duration must be a whole number of minutes, e.g. 120.") from None
    if minutes <= 0:
        raise ValueError("Duration must be a positive number of minutes.")
    if minutes > MAX_DURATION_MINUTES:
        raise ValueError("That duration is implausibly long. Keep it under a week.")
    return minutes


def _pick_forum_tags(forum: discord.ForumChannel) -> List[discord.ForumTag]:
    """Defensive tag handling: only apply a tag if the forum requires one."""
    if not forum.flags.require_tag:
        return []
    available = forum.available_tags
    if not available:
        return []
    preferred = next(
        (t for t in available if t.name.strip().lower() in {"event", "events"}),
        available[0],
    )
    return [preferred]


def _event_url(guild_id: int, event_id: int) -> str:
    return f"https://discord.com/events/{guild_id}/{event_id}"


def _opening_post(name: str, description: str, start_unix: int, event_link: str) -> str:
    return (
        f"**{name}**\n\n"
        f"{description}\n\n"
        f"🗓️ Starts <t:{start_unix}:F> (<t:{start_unix}:R>)\n"
        f"📅 Event: {event_link}\n\n"
        f"Use this thread to chat about it."
    )


def notes_of(opening: str) -> str:
    """The description, from what `_opening_post` wrote."""
    return opening.split("\n\n", 1)[-1].split("🗓️ Starts ", 1)[0].strip()


def _with_thread_link(description: str, thread_link: Optional[str]) -> str:
    """The event's description with its discussion link, when there's room."""
    line = f"{THREAD_LINE}{thread_link}" if thread_link else ""
    if len(description) + len(line) <= EVENT_DESC_MAX:
        description += line
    return description[:EVENT_DESC_MAX]


def _without_thread_link(description: Optional[str]) -> str:
    return (description or "").split(THREAD_LINE, 1)[0].strip()


def _time_text(local: datetime) -> str:
    """The way `_parse_time` reads it: 7:30pm."""
    return local.strftime("%I:%M%p").lstrip("0").lower()


def _weeks_later(start: datetime, weeks: int) -> datetime:
    """The same UK clock time that many weeks on, across a clock change too."""
    local = start.astimezone(_tz(UK_TZ_NAME)).replace(tzinfo=None) + timedelta(weeks=weeks)
    return local.replace(tzinfo=_tz(UK_TZ_NAME)).astimezone(timezone.utc)


def _is_image(attachment: discord.Attachment) -> bool:
    return (attachment.content_type or "").lower().startswith("image/")


def _format_reminder(template: str, event_name: str, event_link: str, thread_url: Optional[str]) -> str:
    # Drop the trailing {thread} line cleanly when there's no thread to link.
    return template.format(
        event=event_name, event_link=event_link, thread=thread_url or ""
    ).rstrip()


class EventProblem(Exception):
    """Why it couldn't be done, worded for whoever asked."""


NOT_ANNOUNCED = "I couldn't post the announcement. The event and its thread are live."


def ping_text(name: str, start_unix: int, link: str) -> str:
    return f"**{name}** starts <t:{start_unix}:F> (<t:{start_unix}:R>)\n{link}"


# ──────────────────────────────────────────────────────────────
# Popup form (modal)
# ──────────────────────────────────────────────────────────────
class EventModal(discord.ui.Modal, title="Create an event"):
    # Exactly 5 text inputs — Discord's per-modal maximum.
    name = discord.ui.TextInput(
        label="Event name",
        placeholder="Movie night",
        max_length=EVENT_NAME_MAX,
        required=True,
    )
    date = discord.ui.TextInput(
        label="Date (YYYY-MM-DD)",
        placeholder="2026-06-20",
        max_length=10,
        required=True,
    )
    time = discord.ui.TextInput(
        label="Start time (AM/PM)",
        placeholder="7:30pm  or  7pm",
        max_length=8,
        required=True,
    )
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        max_length=900,
        required=True,
    )
    duration = discord.ui.TextInput(
        label="Duration in minutes (optional)",
        placeholder="120 (defaults to 2 hours)",
        max_length=5,
        required=False,
    )

    def __init__(self, cog: "EventsCog", image: Optional[discord.Attachment]):
        super().__init__()
        self.cog = cog
        self.image = image

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog._build_event(interaction, self)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        LOG.exception("EventModal failed", exc_info=error)
        msg = "Something went wrong creating the event. Mittens knocked it off the table. 🐾"
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)


class EventEditModal(discord.ui.Modal, title="Edit the event"):
    """The same five boxes as `/event`, filled in with what's there now."""

    def __init__(self, cog: "EventsCog", event: discord.ScheduledEvent):
        super().__init__()
        self.cog = cog
        self.event_id = event.id
        local = event.start_time.astimezone(_tz(UK_TZ_NAME))
        minutes = ""
        if event.end_time is not None:
            minutes = str(int((event.end_time - event.start_time).total_seconds() // 60))
        self.name = discord.ui.TextInput(
            label="Event name", default=event.name, max_length=EVENT_NAME_MAX
        )
        self.date = discord.ui.TextInput(
            label="Date (YYYY-MM-DD)", default=local.strftime("%Y-%m-%d"), max_length=10
        )
        self.time = discord.ui.TextInput(
            label="Start time, UK (AM/PM)", default=_time_text(local), max_length=8
        )
        self.description = discord.ui.TextInput(
            label="Description", style=discord.TextStyle.paragraph, max_length=EVENT_DESC_MAX,
            required=False,
            default=_without_thread_link(event.description)[:EVENT_DESC_MAX] or None,
        )
        self.duration = discord.ui.TextInput(
            label="Minutes long (blank keeps it as it is)", required=False, max_length=5,
            default=minutes if len(minutes) <= 5 else None,
        )
        for box in (self.name, self.date, self.time, self.description, self.duration):
            self.add_item(box)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog._edit_event(interaction, self)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        LOG.exception("EventEditModal failed", exc_info=error)
        await _say(interaction, "Something went wrong changing the event. Check it in Events.")


class PingRoleView(discord.ui.View):
    """Offered to whoever made the event: ping one activity role about it.

    It goes to the activity ping channel, the only place those roles agreed to
    be pinged, and only once per event.
    """

    def __init__(self, name: str, start_unix: int, link: str):
        super().__init__(timeout=600)
        from cogs.onboarding import activity_roles  # noqa: PLC0415

        self.text = ping_text(name, start_unix, link)
        self.pick = discord.ui.Select(
            placeholder="Ping an activity role (optional)",
            options=[
                discord.SelectOption(label=label, value=str(rid))
                for label, rid in activity_roles()[:25]
            ],
        )
        self.pick.callback = self._ping
        self.add_item(self.pick)

    async def _ping(self, interaction: discord.Interaction) -> None:
        try:
            role, channel = ping_target(interaction.guild, int(self.pick.values[0]))
        except EventProblem as exc:
            return await _say(interaction, str(exc))
        self.stop()
        await interaction.response.edit_message(view=None)
        try:
            await ping_role(role, channel, self.text)
        except EventProblem as exc:
            return await _say(interaction, str(exc))
        await _say(interaction, f"Pinged **{role.name}** in {channel.mention}.")


def ping_target(guild: discord.Guild, role_id: int) -> tuple[discord.Role, discord.TextChannel]:
    role = guild.get_role(role_id)
    channel = guild.get_channel(settings.channel_id("activity_pings"))
    if role is None or channel is None:
        raise EventProblem("I can't find that role or the activity ping channel.")
    if not role.mentionable and not channel.permissions_for(guild.me).mention_everyone:
        raise EventProblem(f"I'm not allowed to ping that role. I need **Mention All Roles** in {channel.mention}.")
    return role, channel


async def ping_role(role: discord.Role, channel: discord.TextChannel, text: str) -> None:
    try:
        await channel.send(f"{role.mention} {text}", allowed_mentions=discord.AllowedMentions(roles=[role]))
    except discord.HTTPException as exc:
        LOG.exception("could not ping an activity role")
        raise EventProblem(f"I couldn't post in {channel.mention}, so nobody was pinged.") from exc


class CancelEventView(discord.ui.View):
    def __init__(self, cog: "EventsCog", event_id: int):
        super().__init__(timeout=300)
        self.cog = cog
        self.event_id = event_id

    @discord.ui.button(label="Yes, cancel it", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, _b: discord.ui.Button) -> None:
        self.stop()
        await self.cog._cancel_event(interaction, self.event_id)

    @discord.ui.button(label="Keep it", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, _b: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Left alone.", view=None)


async def _say(interaction: discord.Interaction, text: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


# ──────────────────────────────────────────────────────────────
# Cog
# ──────────────────────────────────────────────────────────────
class EventsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # Guards the JSON ledger against the create-path and the loop writing at once.
        self._state_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        if not self.reminder_loop.is_running():
            self.reminder_loop.start()

    def cog_unload(self) -> None:
        if self.reminder_loop.is_running():
            self.reminder_loop.cancel()

    @app_commands.command(
        name="event",
        description="Create a scheduled event, a forum discussion thread, and announce both.",
    )
    @app_commands.describe(image="Optional cover image for the event.")
    async def event(
        self,
        interaction: discord.Interaction,
        image: Optional[discord.Attachment] = None,
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("Guild only.", ephemeral=True)

        # Restrict where the command runs and who may run it. These gates must come
        # before send_modal — we get exactly one response (an error OR the popup).
        if interaction.channel is None or interaction.channel.id not in COMMAND_CHANNEL_IDS:
            return await interaction.response.send_message(
                f"Use this in <#{COMMAND_CHANNEL_ID}> or <#{GENERAL_CHANNEL_ID}>. "
                "Mittens is very strict and deeply annoying.",
                ephemeral=True,
            )
        if not permissions.can_run_events(interaction.user):
            return await interaction.response.send_message(
                "You don’t have paws for that. 🐾",
                ephemeral=True,
            )

        # Fail fast on a non-image attachment *before* opening the form, since we
        # can't send both an error and a modal as the single allowed response.
        if image is not None and not _is_image(image):
            return await interaction.response.send_message(
                "That attachment isn't an image. Attach a picture, or leave it empty.",
                ephemeral=True,
            )

        # Single option done; open the popup (image is optional and may be None).
        modal = EventModal(self, image)
        await interaction.response.send_modal(modal)

    # ──────────────────────────────────────────────────────────
    # The actual work, run when the modal is submitted.
    # ──────────────────────────────────────────────────────────
    async def _build_event(self, interaction: discord.Interaction, modal: EventModal) -> None:
        # Several REST round-trips follow; defer so we don't blow the 3s window.
        await interaction.response.defer(ephemeral=True, thinking=True)

        guild = interaction.guild
        if guild is None:
            return await interaction.followup.send("Guild only.", ephemeral=True)

        name = modal.name.value.strip()
        try:
            start = _parse_start_utc(modal.date.value, modal.time.value)
            duration = _parse_duration(modal.duration.value)
        except (ValueError, RuntimeError) as exc:
            return await interaction.followup.send(str(exc), ephemeral=True)

        image_bytes: Optional[bytes] = None
        image_name: Optional[str] = None
        if modal.image is not None:
            try:
                image_bytes = await modal.image.read()
                image_name = modal.image.filename or "cover.png"
            except discord.HTTPException:
                LOG.warning("Could not download the attached image; continuing without it.")

        try:
            event, thread_link, announced = await self.make(
                guild, name, modal.description.value.strip(), start, start + timedelta(minutes=duration),
                image_bytes, image_name,
            )
        except EventProblem as exc:
            return await interaction.followup.send(str(exc), ephemeral=True)

        event_link = _event_url(guild.id, event.id)
        summary = f"Done. 🐾\n• Event: {event_link}\n• Thread: {thread_link}"
        if not announced:
            summary += f"\n\n⚠️ {NOT_ANNOUNCED}"
        await interaction.followup.send(
            summary + "\n\nWant to ping people who signed up for this kind of thing?",
            view=PingRoleView(name, int(start.timestamp()), event_link), ephemeral=True,
        )

    async def make(
        self, guild: discord.Guild, name: str, description: str, start: datetime, end: datetime,
        image_bytes: Optional[bytes] = None, image_name: Optional[str] = None,
    ) -> tuple[discord.ScheduledEvent, str, bool]:
        """The event, its thread and the announcement, for `/event` and the
        website alike. Returns the event, the thread's link, and whether it could
        be announced. Raises EventProblem when there is no event."""
        if not name:
            raise EventProblem("The event needs a name.")
        if start <= datetime.now(timezone.utc):
            raise EventProblem("That start time is in the past. Pick a future date/time.")
        start_unix = int(start.timestamp())

        # ── Resolve channels ───────────────────────────────────
        forum = guild.get_channel(settings.channel_id("event_forum"))
        general = guild.get_channel(settings.channel_id("events"))
        if not isinstance(forum, discord.ForumChannel):
            raise EventProblem(
                "The events forum channel is missing or isn't a forum. An admin can pick one in the admin panel's settings."
            )
        if not isinstance(general, (discord.TextChannel, discord.Thread)):
            raise EventProblem(
                "The announcement channel is missing. An admin can pick one in the admin panel's settings."
            )

        # ── Step 1: native scheduled event (external) ──────────
        try:
            scheduled_event = await guild.create_scheduled_event(
                name=name,
                description=description[:EVENT_DESC_MAX],
                start_time=start,
                end_time=end,
                entity_type=discord.EntityType.external,
                privacy_level=discord.PrivacyLevel.guild_only,
                location="See forum thread 👇",  # placeholder; updated on the edit pass
                image=image_bytes if image_bytes is not None else MISSING,
            )
        except discord.Forbidden:
            raise EventProblem(
                "I can't create scheduled events here. I need the **Manage Events** permission."
            )
        except discord.HTTPException as exc:
            LOG.exception("create_scheduled_event failed")
            raise EventProblem(
                f"Discord rejected the event: {exc.text or exc}"
            )

        event_link = _event_url(guild.id, scheduled_event.id)

        # ── Step 2: forum post/thread ──────────────────────────
        opening_post = _opening_post(name, description, start_unix, event_link)
        try:
            tags = _pick_forum_tags(forum)
            # No file attachment here on purpose: the event link in the opening post
            # already unfurls the event's cover image into the thread. Attaching the
            # file too would show the same image twice.
            created = await forum.create_thread(
                name=name[:THREAD_NAME_MAX],
                content=opening_post,
                applied_tags=tags,
            )
            thread = created.thread
        except discord.Forbidden:
            await self._safe_delete_event(scheduled_event)
            raise EventProblem(
                "I can't post in the events forum. I need **Create Posts** (Send Messages) "
                "and **Send Messages in Threads** there. The scheduled event was rolled back."
            )
        except discord.HTTPException as exc:
            await self._safe_delete_event(scheduled_event)
            LOG.exception("forum create_thread failed")
            raise EventProblem(
                f"Discord rejected the forum post: {exc.text or exc}. "
                "The scheduled event was rolled back."
            )

        thread_link = thread.jump_url

        # Persist the event->thread mapping so the 1h reminder can link the thread,
        # even after a restart (the loop has no other record of which thread is which).
        try:
            async with self._state_lock:
                state = self._load_state()
                state["threads"][str(scheduled_event.id)] = thread_link
                self._save_state(state)
        except Exception:
            LOG.exception("Failed to persist event->thread mapping (reminder may omit the thread link)")

        # ── Step 3: tie the event back to the thread ───────────
        tied_description = _with_thread_link(description, thread_link)
        try:
            await scheduled_event.edit(
                description=tied_description[:EVENT_DESC_MAX],
                location=thread_link[:EVENT_LOCATION_MAX],
            )
        except discord.HTTPException:
            # Non-fatal: the event and thread both exist; the link-back just didn't apply.
            LOG.exception("scheduled_event.edit failed (event and thread still exist)")

        # ── Step 4: announce both in #general ──────────────────
        embed = discord.Embed(
            title=name,
            description=description,
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="When",
            value=f"<t:{start_unix}:F>\n(<t:{start_unix}:R>)",
            inline=False,
        )
        embed.add_field(name="Event", value=f"[Open in Events]({event_link})", inline=True)
        embed.add_field(name="Discussion", value=f"[Forum thread]({thread_link})", inline=True)

        announce_file = self._make_file(image_bytes, image_name)
        if announce_file is not None:
            embed.set_image(url=f"attachment://{image_name}")

        announced = True
        try:
            await general.send(
                content=f"📢 New event: **{name}**",
                embed=embed,
                file=announce_file or MISSING,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.Forbidden:
            announced = False
            LOG.warning("Could not announce in #general (missing Send Messages/Embed Links).")
        except discord.HTTPException:
            announced = False
            LOG.exception("Announcement send failed")
        return scheduled_event, thread_link, announced

    # ──────────────────────────────────────────────────────────
    # /event_edit, /event_cancel, /event_repeat
    #
    # Commands of their own rather than /event subcommands: Discord won't run a
    # command that has subcommands, so /event itself would have had to change.
    # ──────────────────────────────────────────────────────────
    async def _allowed(self, interaction: discord.Interaction) -> bool:
        """The same two gates as /event. Answers the interaction when it's a no."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            text = "Guild only."
        elif interaction.channel is None or interaction.channel.id not in COMMAND_CHANNEL_IDS:
            text = f"Use this in <#{COMMAND_CHANNEL_ID}> or <#{GENERAL_CHANNEL_ID}>."
        elif not permissions.can_run_events(interaction.user):
            text = "You don’t have paws for that. 🐾"
        else:
            return True
        await _say(interaction, text)
        return False

    async def _find_event(
        self, guild: discord.Guild, raw: str, *, fresh: bool = False
    ) -> Optional[discord.ScheduledEvent]:
        """An event that hasn't started yet, from what the picker handed over."""
        if not raw.isascii() or not raw.isdigit():
            return None
        found = None if fresh else guild.get_scheduled_event(int(raw))
        if found is None:
            try:
                found = await guild.fetch_scheduled_event(int(raw))
            except discord.HTTPException:
                return None
        return found if found.status is discord.EventStatus.scheduled else None

    async def _event_choices(
        self, interaction: discord.Interaction, current: str
    ) -> List[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []
        needle = current.strip().casefold()
        coming = sorted(
            (
                ev for ev in interaction.guild.scheduled_events
                if ev.status is discord.EventStatus.scheduled and needle in ev.name.casefold()
            ),
            key=lambda ev: ev.start_time,
        )
        return [
            app_commands.Choice(
                name=f"{ev.start_time.astimezone(_tz(UK_TZ_NAME)):%d %b %H:%M} · {ev.name}"[:100],
                value=str(ev.id),
            )
            for ev in coming[:25]
        ]

    async def _thread_of(
        self, guild: discord.Guild, url: Optional[str]
    ) -> Optional[discord.Thread]:
        tail = (url or "").rstrip("/").rsplit("/", 1)[-1]
        if not tail.isdigit():
            return None
        try:
            found = guild.get_thread(int(tail)) or await guild.fetch_channel(int(tail))
        except discord.HTTPException:
            return None
        return found if isinstance(found, discord.Thread) else None

    async def _tell(self, guild: discord.Guild, thread: Optional[discord.Thread], text: str) -> None:
        """Say it in #general and in the discussion thread. Neither is fatal."""
        for place in (guild.get_channel(settings.channel_id("events")), thread):
            if place is None:
                continue
            try:
                await place.send(text, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                LOG.warning("Could not post an event update in %s", place.id, exc_info=True)

    @app_commands.command(name="event_edit", description="Change an upcoming event's name, time or description.")
    @app_commands.describe(event="Which event")
    @app_commands.autocomplete(event=_event_choices)
    async def event_edit(self, interaction: discord.Interaction, event: str) -> None:
        if not await self._allowed(interaction):
            return
        found = await self._find_event(interaction.guild, event)
        if found is None:
            return await _say(interaction, "I can't find that one. Pick an upcoming event from the list.")
        await interaction.response.send_modal(EventEditModal(self, found))

    async def _edit_event(self, interaction: discord.Interaction, modal: EventEditModal) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        ev = await self._find_event(guild, str(modal.event_id), fresh=True)
        if ev is None:
            return await _say(interaction, "That event has started, or it's gone.")

        name = modal.name.value.strip()
        description = modal.description.value.strip()
        if not name:
            return await _say(interaction, "The event needs a name.")
        try:
            start = _parse_start_utc(modal.date.value, modal.time.value)
            typed = modal.duration.value.strip()
            length = timedelta(minutes=_parse_duration(typed)) if typed else None
        except (ValueError, RuntimeError) as exc:
            return await _say(interaction, str(exc))

        try:
            await self.change(guild, ev, name, description, start, length)
        except EventProblem as exc:
            return await _say(interaction, str(exc))
        await _say(interaction, f"Changed. 🐾\n{_event_url(guild.id, ev.id)}")

    async def change(
        self, guild: discord.Guild, ev: discord.ScheduledEvent, name: str, description: str,
        start: datetime, length: Optional[timedelta],
    ) -> bool:
        """Saves it and tells people if it moved, which is what it returns."""
        # The form shows whole minutes, so compare whole minutes.
        moved = start != ev.start_time.replace(second=0, microsecond=0)
        if not moved:
            start = ev.start_time
        elif start <= datetime.now(timezone.utc):
            raise EventProblem("That start time is in the past.")
        if length is None and ev.end_time is not None:
            length = ev.end_time - ev.start_time

        async with self._state_lock:
            threads = self._load_state()["threads"]
        url = self._thread_for(ev, threads)
        changes = {"name": name, "description": _with_thread_link(description, url)}
        if moved:
            changes["start_time"] = start
        if length is not None:
            changes["end_time"] = start + length
        try:
            await ev.edit(**changes)
        except discord.HTTPException as exc:
            LOG.exception("event edit failed")
            raise EventProblem(f"Discord rejected the change: {exc.text or exc}") from exc

        if moved:       # a reminder already sent was for the old time
            async with self._state_lock:
                state = self._load_state()
                if state["sent"].pop(f"{ev.id}:{REMINDER_OFFSET_KEY}", None):
                    self._save_state(state)

        thread = await self._thread_of(guild, url)
        # Repeats share one thread, and its opening post is about the first of them.
        if thread is not None and list(threads.values()).count(url) <= 1:
            await self._refresh_thread(
                thread, name, _opening_post(name, description, int(start.timestamp()), _event_url(guild.id, ev.id))
            )
        if moved:
            unix = int(start.timestamp())
            await self._tell(
                guild, thread,
                f"🗓️ **{name}** has moved to <t:{unix}:F> (<t:{unix}:R>).\n{_event_url(guild.id, ev.id)}",
            )
        return moved

    async def _refresh_thread(self, thread: discord.Thread, name: str, content: str) -> None:
        try:
            # A forum post's first message shares the thread's id.
            first = await thread.fetch_message(thread.id)
            if self.bot.user is None or first.author.id != self.bot.user.id:
                return
            if len(content) <= 2000 and first.content != content:
                await first.edit(content=content)
            if thread.name != name[:THREAD_NAME_MAX]:
                await thread.edit(name=name[:THREAD_NAME_MAX])
        except discord.HTTPException:
            LOG.warning("Could not update the thread for %r", name, exc_info=True)

    @app_commands.command(name="event_cancel", description="Call off an upcoming event.")
    @app_commands.describe(event="Which event")
    @app_commands.autocomplete(event=_event_choices)
    async def event_cancel(self, interaction: discord.Interaction, event: str) -> None:
        if not await self._allowed(interaction):
            return
        found = await self._find_event(interaction.guild, event)
        if found is None:
            return await _say(interaction, "I can't find that one. Pick an upcoming event from the list.")
        await interaction.response.send_message(
            f"Cancel **{found.name}**, <t:{int(found.start_time.timestamp())}:F>? "
            "I'll announce it, and say so in its thread. The thread stays.",
            view=CancelEventView(self, found.id), ephemeral=True,
        )

    async def _cancel_event(self, interaction: discord.Interaction, event_id: int) -> None:
        await interaction.response.edit_message(content="Cancelling…", view=None)
        guild = interaction.guild
        ev = await self._find_event(guild, str(event_id), fresh=True)
        if ev is None:
            return await interaction.edit_original_response(content="That event has started, or it's gone.")
        try:
            await self.call_off(guild, ev)
        except EventProblem as exc:
            return await interaction.edit_original_response(content=str(exc))
        await interaction.edit_original_response(content=f"**{ev.name}** is cancelled. 🐾")

    async def call_off(self, guild: discord.Guild, ev: discord.ScheduledEvent) -> None:
        async with self._state_lock:
            url = self._thread_for(ev, self._load_state()["threads"])
        try:
            await ev.cancel()
        except discord.HTTPException as exc:
            LOG.exception("event cancel failed")
            raise EventProblem(f"Discord wouldn't cancel it: {exc.text or exc}") from exc
        await self._tell(
            guild, await self._thread_of(guild, url),
            f"❌ **{ev.name}** on <t:{int(ev.start_time.timestamp())}:F> has been cancelled.",
        )

    @app_commands.command(name="event_repeat", description="Copy an upcoming event to the weeks after it.")
    @app_commands.describe(
        event="Which event", every="How far apart", times="How many more to add (1–50)"
    )
    @app_commands.choices(every=[
        app_commands.Choice(name="every week", value=1),
        app_commands.Choice(name="every 2 weeks", value=2),
        app_commands.Choice(name="every 4 weeks", value=4),
    ])
    @app_commands.autocomplete(event=_event_choices)
    async def event_repeat(
        self, interaction: discord.Interaction, event: str,
        every: app_commands.Choice[int], times: app_commands.Range[int, 1, MAX_REPEATS],
    ) -> None:
        if not await self._allowed(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        ev = await self._find_event(guild, event)
        if ev is None:
            return await _say(interaction, "I can't find that one. Pick an upcoming event from the list.")

        dates, problem = await self.repeat(guild, ev, every.value, times)
        trouble = f"\n⚠️ Then Discord stopped me: {problem}" if problem else ""
        if not dates:
            return await _say(interaction, f"No repeats were added.{trouble}")
        listed = "\n".join(f"• <t:{unix}:F>" for unix in dates)
        await _say(
            interaction,
            f"Added {len(dates)}. Each one is its own event, so you can edit or cancel "
            f"them separately.\n{listed}{trouble}",
        )

    async def repeat(
        self, guild: discord.Guild, ev: discord.ScheduledEvent, weeks: int, times: int
    ) -> tuple[List[int], str]:
        """Copies it to the weeks after, and says so. Returns when they are, and
        what stopped it if Discord did."""
        cover = MISSING
        if ev.cover_image is not None:
            try:
                cover = await ev.cover_image.read()
            except discord.HTTPException:
                LOG.warning("Could not copy the cover of event %s", ev.id, exc_info=True)
        async with self._state_lock:
            url = self._thread_for(ev, self._load_state()["threads"])
        where = (
            {"location": ev.location or "See the description"}
            if ev.entity_type is discord.EntityType.external else {"channel": ev.channel}
        )

        dates: List[int] = []
        problem = ""
        for n in range(1, times + 1):
            start = _weeks_later(ev.start_time, weeks * n)
            try:
                copy = await guild.create_scheduled_event(
                    name=ev.name,
                    description=ev.description or MISSING,
                    start_time=start,
                    end_time=start + (ev.end_time - ev.start_time) if ev.end_time else MISSING,
                    entity_type=ev.entity_type,
                    privacy_level=discord.PrivacyLevel.guild_only,
                    image=cover,
                    **where,
                )
            except discord.HTTPException as exc:
                LOG.exception("event repeat failed")
                problem = str(exc.text or exc)
                break
            dates.append(int(start.timestamp()))
            if url:     # they share the original's thread
                async with self._state_lock:
                    state = self._load_state()
                    state["threads"][str(copy.id)] = url
                    self._save_state(state)

        if dates:
            listed = "\n".join(f"• <t:{unix}:F>" for unix in dates)
            await self._tell(
                guild, await self._thread_of(guild, url), f"🔁 **{ev.name}** will be back:\n{listed}"
            )
        return dates, problem

    # ──────────────────────────────────────────────────────────
    # Small helpers
    # ──────────────────────────────────────────────────────────
    @staticmethod
    def _make_file(data: Optional[bytes], filename: Optional[str]) -> Optional[discord.File]:
        """Fresh discord.File per send — a BytesIO is consumed once it's uploaded."""
        if not data:
            return None
        return discord.File(io.BytesIO(data), filename=filename or "cover.png")

    @staticmethod
    async def _safe_delete_event(event: discord.ScheduledEvent) -> None:
        try:
            await event.delete()
        except discord.HTTPException:
            LOG.exception("Failed to roll back scheduled event %s", event.id)

    # ──────────────────────────────────────────────────────────
    # Reminders — restart-safe 1-hour-before nudge.
    # ──────────────────────────────────────────────────────────
    @tasks.loop(minutes=1)
    async def reminder_loop(self) -> None:
        guild = self.bot.get_guild(GUILD_ID)
        if guild is None:
            return
        channel = guild.get_channel(settings.channel_id("events"))
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return

        # The events live server-side, so we re-read them every tick — nothing about
        # the schedule is kept in memory or needs to survive a restart.
        try:
            events = await guild.fetch_scheduled_events()
        except discord.HTTPException:
            LOG.exception("fetch_scheduled_events failed")
            return

        now = datetime.now(timezone.utc)
        async with self._state_lock:
            state = self._load_state()
            sent: Dict[str, bool] = state["sent"]
            threads: Dict[str, str] = state["threads"]
            live_ids = set()
            changed = False
            dm_queue: Dict[str, list] = state["dms"]
            to_dm = []

            for ev in events:
                try:
                    if ev.status is not discord.EventStatus.scheduled or ev.start_time is None:
                        continue
                    live_ids.add(str(ev.id))

                    key = f"{ev.id}:{REMINDER_OFFSET_KEY}"
                    trigger = ev.start_time - REMINDER_OFFSET
                    if key in sent:
                        # Still listed means a restart interrupted the DMs.
                        if str(ev.id) in dm_queue:
                            if trigger <= now <= trigger + REMINDER_CATCHUP_GRACE:
                                to_dm.append(ev)
                            else:
                                del dm_queue[str(ev.id)]
                                changed = True
                        continue

                    if now < trigger:
                        continue  # not time yet

                    # Stale: event already started, or we're so far past the 1-hour mark
                    # (after downtime) that "60 minutes" would be wrong. Suppress silently.
                    if now >= ev.start_time or now > trigger + REMINDER_CATCHUP_GRACE:
                        sent[key] = True
                        changed = True
                        continue

                    thread_url = self._thread_for(ev, threads)
                    event_link = _event_url(guild.id, ev.id)
                    await self._post_reminder(ev, channel, event_link, thread_url)
                    sent[key] = True
                    dm_queue[str(ev.id)] = []
                    to_dm.append(ev)
                    changed = True
                except Exception:
                    LOG.exception("Reminder handling failed for event %s", getattr(ev, "id", "?"))

            # Prune ledger entries for events that are no longer scheduled (started,
            # cancelled, or deleted) so the file can't grow without bound.
            for key in list(sent.keys()):
                if key.split(":", 1)[0] not in live_ids:
                    del sent[key]
                    changed = True
            for eid in list(threads.keys()):
                if eid not in live_ids:
                    del threads[eid]
                    changed = True

            for eid in list(dm_queue.keys()):
                if eid not in live_ids:
                    del dm_queue[eid]
                    changed = True

            if changed:
                self._save_state(state)

        # Outside the lock: DMs are slow, and /event shouldn't have to wait.
        for ev in to_dm:
            try:
                await self._dm_subscribers(
                    ev, _event_url(guild.id, ev.id), self._thread_for(ev, threads),
                    dm_queue.get(str(ev.id), []),
                )
            except Exception:
                LOG.exception("Reminder DMs failed for event %s", ev.id)

    @reminder_loop.before_loop
    async def _before_reminder_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _post_reminder(
        self,
        ev: discord.ScheduledEvent,
        channel: discord.abc.Messageable,
        event_link: str,
        thread_url: Optional[str],
    ) -> None:
        # Public nudge in #general — no ping, just visible.
        public = _format_reminder(PUBLIC_REMINDER, ev.name, event_link, thread_url)
        try:
            await channel.send(public, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            LOG.exception("Failed to post public reminder for event %s", ev.id)

    async def _dm_subscribers(
        self, ev: discord.ScheduledEvent, event_link: str, thread_url: Optional[str], done: list
    ) -> None:
        """DM everyone who clicked Interested, skipping anyone already told.

        Each name is written down as it goes, so a restart halfway carries on
        from there instead of messaging everybody a second time.
        """
        eid = str(ev.id)
        dm = _format_reminder(DM_REMINDER, ev.name, event_link, thread_url)
        try:
            async for user in ev.users():
                if user.id in done:
                    continue
                done.append(user.id)
                await self._save_dms(eid, done)
                try:
                    await user.send(dm)
                except discord.HTTPException:
                    pass  # DMs off, blocked, or a bot — not our problem
        except discord.HTTPException:
            LOG.exception("Failed to enumerate subscribers for event %s", ev.id)
        await self._save_dms(eid, None)

    async def _save_dms(self, eid: str, done: Optional[list]) -> None:
        async with self._state_lock:
            state = self._load_state()
            if done is None:
                state["dms"].pop(eid, None)
            else:
                state["dms"][eid] = list(done)
            self._save_state(state)

    @staticmethod
    def _thread_for(ev: discord.ScheduledEvent, threads: Dict[str, str]) -> Optional[str]:
        url = threads.get(str(ev.id))
        if url:
            return url
        # Fallback for events we didn't record (e.g. created before this feature): we
        # set the event's location to the thread jump_url, so reuse it if it looks right.
        loc = ev.location or ""
        return loc if loc.startswith("https://discord.com/channels/") else None

    # ── JSON ledger on the Railway volume ──────────────────────
    def _load_state(self) -> Dict[str, dict]:
        raw = storage.load_json(STATE_PATH, default=None)
        if not isinstance(raw, dict):
            return {"sent": {}, "threads": {}, "dms": {}}
        return {
            "sent": dict(raw.get("sent", {})),
            "threads": dict(raw.get("threads", {})),
            "dms": dict(raw.get("dms", {})),
        }

    def _save_state(self, state: Dict[str, dict]) -> None:
        storage.save_json(STATE_PATH, state)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventsCog(bot))
