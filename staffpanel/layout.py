"""What is on the staff panel. **Adding a button is adding a line here.**
"""
from __future__ import annotations

import discord
from discord import app_commands

from staffpanel import settings_screens
from staffpanel.core import (
    Action,
    Pick,
    Section,
    _FLOWS,
    _GATES,
    _KIND_WORD,
    _duration_arg,
)
from staffpanel.forms import (
    _MODALS,
)
from staffpanel.lines_editor import (
    _flow_avatar_add,
    _flow_lines,
)

_FLOWS.update(settings_screens.FLOWS)
_FLOWS.update({
    "lines": _flow_lines,
    "avatar_add": _flow_avatar_add,
})


# ── what each button is ───────────────────────────────────────────────────────

_CHANNEL = Pick("channel", "channel")
_MEMBER = Pick("member", "member")
_USER = Pick("member", "user")
_TIMEOUT_LENGTH = Pick("minutes", "duration", cast=_duration_arg)
_EVENT = Pick("event", "event")
_EVERY = Pick("every", "every", cast=lambda n: app_commands.Choice(name="", value=int(n)))
_TIMES = Pick("times", "times", cast=int)
_AVATAR = Pick("avatar", "pick")
_ADDED_AVATAR = Pick("added_avatar", "name")


def _sections() -> tuple[Section, ...]:
    """The registry. Adding a button is adding a line here.

    Each `gate` mirrors what its command already checks rather than being chosen
    afresh, so the panel cannot quietly widen access — and where a command has a
    gate of its own beyond that (a channel, a role) it still enforces it,
    and says no in its own words.
    """
    return (
        Section("Discord Moderation", "🧹", (
            Action("Purge", "🧽", "mod", "purge",
                   blurb="Delete the last N messages in a channel. Up to 200, and nothing over 14 days old.",
                   style=discord.ButtonStyle.danger,
                   picks=(_CHANNEL,), modal="purge"),
            Action("Timeout", "⏳", "mod", "timeout",
                   blurb="Mute a member everywhere for as long as you say. Wears off on its own.",
                   style=discord.ButtonStyle.danger,
                   picks=(_USER, _TIMEOUT_LENGTH)),
            Action("Untimeout", "🕊️", "mod", "untimeout",
                   blurb="Let a member out early.",
                   picks=(_USER,)),
            Action("Warn", "⚠️", "mod", "warn",
                   blurb="Write a warning down and send it to them privately.",
                   style=discord.ButtonStyle.danger,
                   picks=(_USER,), modal="reason"),
            Action("Member history", "📜", "mod", "history",
                   blurb="Every warning and timeout Mittens has recorded for a member. Only you see it.",
                   picks=(_USER,)),
            Action("Remove a warning", "↩️", "mod", "warning_remove",
                   blurb="Take a warning back. You need its number, which Member history shows.",
                   picks=(_USER,), modal="number"),
        )),
        Section("Change an Event", "🗓️", (
            Action("Edit", "✏️", "events", "event_edit",
                   blurb="Change an upcoming event's name, time, description or length.",
                   picks=(_EVENT,)),
            Action("Repeat", "🔁", "events", "event_repeat",
                   blurb="Copy an event to the weeks after it, up to 8 more times.",
                   picks=(_EVENT, _EVERY, _TIMES)),
            Action("Cancel", "❌", "events", "event_cancel",
                   blurb="Call an event off. It asks first, then tells everyone.",
                   style=discord.ButtonStyle.danger, picks=(_EVENT,)),
        )),
        Section("Bot Panels", "🚪", (
            Action("Repost Landing Zone and Get Roles Panels", "🚪", "admin", "setup_panels",
                   blurb="Both doors at once: a fresh ✅ gate in the landing zone and a fresh "
                         "set of role menus in get-roles. The old ones are cleared.",
                   confirm="Posts a new gate and a new set of role menus, each in its own "
                           "channel, and deletes the ones they replace. Anyone mid-click on "
                           "an old menu will need the new one."),
            Action("Download a backup", "💾", "administrator", "backup",
                   blurb="A copy of everything Mittens remembers, photos included. Only you see it."),
            Action("Repost pet panel", "🐾", "admin", "petpanel",
                   blurb="Put the pet panel back at the bottom of the pet channel — after a purge, mostly."),
        )),
        Section("Settings and Health", "⚙️", (
            Action("Health check", "🩺", "staff", opens="health",
                   blurb="Is everything working? Backups, errors, anything that has stopped."),
            Action("Channels", "📍", "admin", opens="channels",
                   blurb="Where Mittens posts things: reports, birthdays, resets, the weekly backup."),
            Action("On and off", "🎚️", "admin", opens="switches",
                   blurb="Turn a feature off for a while, or back on."),
            Action("Role menus", "🏷️", "admin", opens="role_menus",
                   blurb="Add or remove a server or activity role in get-roles."),
        )),
        Section("Birthdays", "🎂", (
            Action("Birthday List", "📋", "admin", "birthday check",
                   blurb="Every birthday saved, in date order. Posted here for everyone in the channel."),
            Action("Today's", "🎈", "admin", "birthday today",
                   blurb="Who is having one today, if anyone."),
            Action("Add Birthday", "➕", "admin", "birthday add",
                   blurb="Write one down for somebody — a correction, or for whoever never set theirs.",
                   picks=(_MEMBER,), modal="birthday"),
            Action("Remove Birthday", "✂️", "admin", "birthday remove",
                   blurb="Cross a member out of the birthday list.",
                   style=discord.ButtonStyle.danger, picks=(_MEMBER,),
                   confirm="Deletes that member's birthday. They'd have to set it again themselves."),
        )),
        Section("Mittens the Menace", "😼", (
            Action("Rotate Mittens' Discord status", "🔄", "staff", "status_now",
                   blurb="Give him a new status line right now instead of waiting for the rotation."),
            Action("Generate Discord Status Ideas", "💡", "staff", "status_ideas",
                   blurb="Read the last month of chat and suggest new status lines — to you only, "
                         "in a block you can copy straight into the lines editor.",
                   kwargs={"private": True}),
            Action("Mittens custom lines", "✒️", "admin", opens="lines",
                   blurb="Everything he says at random — statuses, resets, timeouts, pet chatter. "
                         "Read them, change them, add your own, put the originals back."),
        ), subs=(
            Section("Avatar", "🖼️", (
                Action("Avatar schedule", "📅", "staff", "avatar_schedule",
                       blurb="Which picture is up, why, and what's coming next."),
                Action("Add an avatar", "📷", "admin", opens="avatar_add",
                       blurb="Name it, give it a start and end date, then post the picture here. "
                             "He'll refuse dates that clash with something already booked."),
                Action("Remove an avatar", "🗑️", "admin", "avatar_remove",
                       blurb="Take a hand-added picture back out. The built-in occasions stay.",
                       style=discord.ButtonStyle.danger, picks=(_ADDED_AVATAR,)),
                Action("Sync the avatar", "🔃", "admin", "avatar_sync",
                       blurb="Check today's date and put the right picture up now.",
                       kwargs={"force": False}),
                Action("Manually change avatar", "📌", "admin", "avatar_set",
                       blurb="Hold his picture on one of them, or hand it back to the calendar with 'auto'.",
                       picks=(_AVATAR,)),
            ), blurb="His face: what's up now, what's next, and adding your own."),
        )),
    )


def _home_actions() -> tuple[Action, ...]:
    """Buttons on the home screen itself, for a job with no drawer around it."""
    return (
        Action("Create an Event", "🎉", "staff", "event",
               blurb="The event form: scheduled event, forum thread, and the announcement."),
    )


SECTIONS: tuple[Section, ...] = _sections()
HOME_ACTIONS: tuple[Action, ...] = _home_actions()


def _walk_sections(sections: tuple[Section, ...]) -> list[Section]:
    """Every drawer, sub-drawers included — the budget applies to all of them."""
    found: list[Section] = []
    for section in sections:
        found.append(section)
        found.extend(_walk_sections(section.subs))
    return found


def _all_actions() -> list[Action]:
    found = list(HOME_ACTIONS)
    for section in _walk_sections(SECTIONS):
        found.extend(section.actions)
    return found


# Layout is data, so the layout rules are checked at import — a drawer that
# can't fit its own Back button is a mistake to find on deploy, not when a mod
# opens it three days later.
for _s in _walk_sections(SECTIONS):
    _items = len(_s.subs) + len(_s.actions)
    assert _items // 5 <= 4, f"{_s.label}: Back has no row"
    assert (_items + 4) // 5 <= 5, f"{_s.label}: too many buttons for five rows"
    # The legend goes in the embed description, which Discord caps at 4096.
    _legend = sum(len(_a.label) + len(_a.blurb) + 8 for _a in _s.actions) + len(_s.blurb) + 80
    assert _legend <= 4096, f"{_s.label}: legend is {_legend} chars, Discord allows 4096"
for _a in _all_actions():
    assert _a.gate in _GATES, f"{_a.label}: no such gate {_a.gate!r}"
    assert _a.command or _a.opens or _a.parked, f"{_a.label}: does nothing"
    assert not (_a.command and _a.opens), f"{_a.label}: is both a command and a flow"
    assert _a.opens in _FLOWS or not _a.opens, f"{_a.label}: no flow {_a.opens!r}"
    assert _a.modal is None or _a.modal in _MODALS, f"{_a.label}: no modal {_a.modal!r}"
    # A pick screen is one select per pick, then Continue and Back below.
    assert len(_a.picks) + 1 <= 5, f"{_a.label}: {len(_a.picks)} picks needs too many rows"
    for _p in _a.picks:
        assert _p.kind in _KIND_WORD, f"{_a.label}: no dropdown for {_p.kind!r}"
assert len(SECTIONS) + len(HOME_ACTIONS) <= 24, "home holds 24 buttons plus Slash Commands"
