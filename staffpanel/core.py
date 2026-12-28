"""Who may use the staff panel, how it reaches the real commands, and the shapes
everything else is built from. See `cogs/admin_panel.py` for how it all fits.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Optional

import discord
from discord import app_commands
from discord.ext import commands

from common import ids, permissions, storage

if TYPE_CHECKING:
    from cogs.admin_panel import AdminPanel

log = logging.getLogger("cozy.admin_panel")

# Where the panel lives: the staff channel that already collects the output of
# some of its own buttons — the status ideas land here.
PANEL_CHANNEL_ID = ids.PANEL_CHANNEL_ID

PANEL_PATH = storage.DATA_DIR / "admin_panel.json"

PANEL_TITLE = "😾 Mittens' Panel"

# Every title the panel has ever had. This is what the sweeper matches on when
# it clears old panels out of the channel, so a title it doesn't recognise is a
# message nothing will ever tidy up. Add names here when the title changes;
# never remove one — an old name costs nothing and dropping it strands whatever
# is still sitting in the channel wearing it.
PANEL_TITLES: frozenset[str] = frozenset({PANEL_TITLE})
STRAY_SCAN = 100
STRAY_DELETE_CAP = 40

# How long the channel has to go quiet before the panel moves to the bottom. A
# burst of conversation has to cost exactly one repost; the floor underneath is
# the circuit breaker in case anything ever makes the panel react to its own
# arrival, which produces a new panel every few seconds, forever — pet_care
# shipped that bug once, and this is deliberately not derived from the debounce.
REPOST_DEBOUNCE = 3.0
MIN_PLACE_INTERVAL = 8.0

# How long a private screen stays live. Under Discord's own 15-minute limit on
# an interaction token, so a stale one goes grey rather than throwing
# "This interaction failed" at you.
SESSION_TIMEOUT = 12 * 60

BUTTON_STYLE = discord.ButtonStyle.primary

# Mittens' pink, the same one the pet panel uses, so his two panels read as one
# bot. Red stays reserved for the buttons that delete or publish things.
COLOUR = discord.Colour(0xE0708A)
COLOUR_DANGER = discord.Colour.from_str("#ED4245")

DENY = "You don't have paws for that. 🐾"

# The lines editor: how many lines to a page, and how much of a long one the
# list shows before it is cut.
LINES_PER_PAGE = 10
LINES_PREVIEW = 180


# ── the gates, as data ────────────────────────────────────────────────────────
#
# Each `Action` names the gate its own command uses, so the panel shows you what
# you can press. The rules themselves are in `common/permissions.py`.

_GATES: dict[str, Callable[[discord.Member], bool]] = {
    "owner": permissions.is_owner,
    "administrator": permissions.is_administrator,
    "admin": permissions.is_admin,
    "staff": permissions.is_staff,
    "mod": permissions.has_staff_role,
    "events": permissions.can_run_events,
}

may_open = permissions.may_open_panel


def _passes(gate: str, member: discord.Member) -> bool:
    return _GATES[gate](member)


# ── reaching the real commands ────────────────────────────────────────────────

def _find_command(
    bot: commands.Bot, qualified: str, guild: Optional[discord.Guild]
) -> Optional[app_commands.Command]:
    """Look a slash command up by qualified name, e.g. "birthday remove".

    Both scopes are searched because `bot.py` copies the global set into the dev
    guild when GUILD_ID is set and syncs globally when it isn't, so which scope
    holds a command depends on how the bot was started.
    """
    scopes: list[Any] = [guild, None] if guild else [None]
    parts = qualified.split()
    for scope in scopes:
        node: Any = bot.tree.get_command(parts[0], guild=scope)
        for part in parts[1:]:
            if not isinstance(node, app_commands.Group):
                node = None
                break
            node = node.get_command(part)
        if isinstance(node, app_commands.Command):
            return node
    return None


async def _checks_pass(
    cmd: app_commands.Command, interaction: discord.Interaction
) -> Optional[str]:
    """None if the command's own decorators would have let this through.

    The tree runs these before a typed command; calling `.callback` doesn't, so
    the panel runs them itself. Without it a button would be a wider door than
    the command it stands for.

    A check that raises is a refusal (that is how `pet_care`'s gates and
    discord.py's own `has_permissions` say no), and its message is worth more
    than anything invented here, so it comes back as the reason.
    """
    for check in getattr(cmd, "checks", []):
        try:
            result = check(interaction)
            if asyncio.iscoroutine(result):
                result = await result
        except app_commands.AppCommandError as e:
            return str(e) or DENY
        except Exception:
            log.debug("[panel] a check on /%s blew up", cmd.qualified_name, exc_info=True)
            return DENY
        if not result:
            return DENY
    return None


async def _call(interaction: discord.Interaction, qualified: str, **kwargs: Any) -> None:
    """Run a slash command's own callback on this interaction.

    The interaction handed in must be *unanswered* — the callback answers it, in
    its own words, exactly as it would have if you had typed the command. That
    is the whole point, and it is the constraint that shapes every flow here: a
    button that has to ask something first spends its own interaction on the
    asking and passes the fresh one along to this.
    """
    bot: commands.Bot = interaction.client  # type: ignore[assignment]
    cmd = _find_command(bot, qualified, interaction.guild)
    if cmd is None:
        await _fail(interaction, f"`/{qualified}` isn't loaded right now.")
        return

    refusal = await _checks_pass(cmd, interaction)
    if refusal is not None:
        await _fail(interaction, refusal)
        return

    try:
        if cmd.binding is not None:
            await cmd.callback(cmd.binding, interaction, **kwargs)
        else:
            await cmd.callback(interaction, **kwargs)  # type: ignore[call-arg]
    except Exception:
        log.exception("[panel] /%s failed", qualified)
        await _fail(interaction, f"`/{qualified}` went wrong. The log has the details.")


async def _fail(interaction: discord.Interaction, text: str) -> None:
    """Say so, whether or not the interaction has already been answered."""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(f"❌ {text}", ephemeral=True)
        else:
            await interaction.response.send_message(f"❌ {text}", ephemeral=True)
    except discord.HTTPException:
        log.debug("[panel] could not deliver an error message", exc_info=True)


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# ── the registry ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Pick:
    """Something a command needs that a dropdown supplies.

    `kind` is which dropdown ("channel", "member", "minutes", "avatar",
    "added_avatar") and `param` is what that value is called in the command's
    signature — they differ often enough to be worth separating: the same member
    dropdown feeds `user=` to `/timeout` and `member=` to `/birthday remove`.

    `cast` bridges the rest of the gap. A dropdown can only hand back a string
    or a Discord object, and `/timeout` wants "10m".
    """
    kind: str
    param: str
    required: bool = True
    cast: Optional[Callable[[Any], Any]] = None


@dataclass(frozen=True)
class Action:
    """One button, and everything about what pressing it does.

    Declarative rather than a callback, because the steps compose: a button may
    need a dropdown value, *then* a confirmation, *then* a modal, and spelling
    that out as data keeps the order in one place instead of in twenty closures.

    `opens` is the escape hatch, for the two buttons that are not a command at
    all — the lines editor is screens, and adding an avatar has to wait for an
    upload. Everything else is `command`.

    `blurb` is the line the drawer prints next to the button. It is written here
    rather than read off the command's own description because a button is not
    always the whole command, and because a description written for the
    slash-command picker is written for whoever is typing it. Left out, the
    drawer falls back to the live command description, so a new action still
    says something.
    """
    label: str
    emoji: str
    gate: str
    command: str = ""
    opens: str = ""                  # key into _FLOWS, for the non-command buttons
    blurb: str = ""
    style: discord.ButtonStyle = BUTTON_STYLE
    confirm: Optional[str] = None
    picks: tuple[Pick, ...] = ()
    modal: Optional[str] = None      # key into _MODALS
    kwargs: dict[str, Any] = field(default_factory=dict)
    parked: str = ""                 # built and visible, but says this instead of running


@dataclass(frozen=True)
class Section:
    """A drawer: a heading, the buttons in it, and any drawer inside it.

    `subs` is for a group that is one idea with several verbs — his avatar is
    add, remove, pin, sync and schedule, and spreading those five across the
    drawer that also rotates his status says they are unrelated things. One
    level and no further: past that you are navigating rather than working.

    `blurb` is a line above the buttons, for a drawer that needs a word of
    warning rather than a description of each button.
    """
    label: str
    emoji: str
    actions: tuple[Action, ...]
    subs: tuple["Section", ...] = ()
    blurb: str = ""


@dataclass
class Session:
    """One person's trip through the panel.

    Ephemeral and per-click, which is what makes the dropdowns safe: the values
    live here, not on a shared message, so two mods can be halfway through the
    same drawer without touching each other. Keyed by *kind* rather than by
    parameter name, so one channel dropdown serves every button in the drawer.
    """
    panel: "AdminPanel"
    member: discord.Member
    values: dict[str, Any] = field(default_factory=dict)

    def gather(self, action: Action) -> Optional[dict[str, Any]]:
        """Map picked values onto the command's parameters, or None if short."""
        out: dict[str, Any] = dict(action.kwargs)
        for pick in action.picks:
            value = self.values.get(pick.kind)
            if value is None:
                if pick.required:
                    return None
                continue
            out[pick.param] = pick.cast(value) if pick.cast else value
        return out

    def missing(self, action: Action) -> list[str]:
        return [
            _KIND_WORD[p.kind]
            for p in action.picks
            if p.required and self.values.get(p.kind) is None
        ]


_KIND_WORD = {
    "channel": "a channel",
    "member": "a member",
    "minutes": "how long",
    "avatar": "a picture",
    "added_avatar": "which one",
    "event": "which event",
    "every": "how far apart",
    "times": "how many more",
}

# `/timeout` parses its own duration string and takes suffixes this list doesn't
# offer, so these are the offer rather than the rule — type the command for the
# awkward ones.
_MINUTE_CHOICES: tuple[int, ...] = (1, 5, 10, 15, 30, 60, 120, 1440)


def _minute_word(minutes: int) -> str:
    if minutes >= 1440:
        days = minutes // 1440
        return f"{days} day{'s' if days != 1 else ''}"
    if minutes >= 60:
        hours = minutes // 60
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


def _duration_arg(minutes: int) -> str:
    """What `/timeout` wants: a string it can parse. It reads "m" as minutes."""
    return f"{int(minutes)}m"




# Buttons that open a screen of their own rather than run a command. Filled in by
# `layout.py`, which can see the screens; declared here so the buttons can look.
_FLOWS: dict[str, Callable[..., Any]] = {}
