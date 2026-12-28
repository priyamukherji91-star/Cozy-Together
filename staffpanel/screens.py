"""The staff panel's private screens and dropdowns.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

import discord
from discord import app_commands
from discord.ext import commands

from staffpanel.core import (
    Action,
    BUTTON_STYLE,
    COLOUR,
    COLOUR_DANGER,
    DENY,
    PANEL_TITLE,
    SESSION_TIMEOUT,
    Section,
    Session,
    _FLOWS,
    _KIND_WORD,
    _MINUTE_CHOICES,
    _call,
    _checks_pass,
    _fail,
    _find_command,
    _minute_word,
    _passes,
    may_open,
)
from staffpanel.forms import (
    _MODALS,
    _modal_title,
)

if TYPE_CHECKING:
    from cogs.admin_panel import AdminPanel

log = logging.getLogger("cozy.admin_panel")


# ── everything without a button ───────────────────────────────────────────────

def _walk(bot: commands.Bot, guild: Optional[discord.Guild]) -> list[app_commands.Command]:
    """Every slash command in the tree, groups flattened, both scopes merged."""

    def expand(node: Any) -> list[app_commands.Command]:
        if isinstance(node, app_commands.Group):
            out: list[app_commands.Command] = []
            for child in node.commands:
                out.extend(expand(child))
            return out
        return [node] if isinstance(node, app_commands.Command) else []

    found: dict[str, app_commands.Command] = {}
    for scope in ([guild, None] if guild else [None]):
        for node in bot.tree.get_commands(guild=scope):
            for cmd in expand(node):
                found.setdefault(cmd.qualified_name, cmd)
    return list(found.values())


async def _catalogue_embed(
    interaction: discord.Interaction, panel: "AdminPanel"
) -> discord.Embed:
    """Everything with no button, discovered from the tree.

    This is the half of "the panel keeps up on its own" that genuinely does: add
    a command anywhere in the bot and it appears here, with no edit to this file.

    Most of Mittens' gates are inline `if` checks in the command body rather than
    decorators, so — exactly as `help.py` notes about itself — they can't be
    introspected, and this list can't be narrowed to what you personally can run.
    It is a list of what exists. The commands still refuse in their own words.
    """
    covered = panel.covered_commands()
    bot: commands.Bot = interaction.client  # type: ignore[assignment]
    listed: list[str] = []
    for cmd in _walk(bot, interaction.guild):
        if cmd.qualified_name in covered:
            continue
        refusal = await _checks_pass(cmd, interaction)
        if refusal is not None:
            continue
        listed.append(f"`/{cmd.qualified_name}` — {cmd.description or '—'}")
    listed.sort()

    embed = discord.Embed(
        title="📖 Everything without a button",
        description="Type these. `/help` is the members' version of this list.",
        colour=COLOUR,
    )
    if not listed:
        embed.add_field(name="​", value="Nothing — every command has a button.")
        return embed

    # Discord caps a field at 1024 characters, so this pours into as many fields
    # as it takes rather than truncating and quietly hiding commands.
    chunk: list[str] = []
    size = 0
    for line in listed:
        if size + len(line) + 1 > 1000 and chunk:
            embed.add_field(name="​", value="\n".join(chunk), inline=False)
            chunk, size = [], 0
        chunk.append(line)
        size += len(line) + 1
    if chunk:
        embed.add_field(name="​", value="\n".join(chunk), inline=False)
    return embed


# ── the dropdowns ─────────────────────────────────────────────────────────────

async def _picked(item: discord.ui.Item, interaction: discord.Interaction) -> None:
    """Redraw the pick screen, or move on if that was the last answer needed."""
    view = item.view
    if isinstance(view, PickScreen) and view.ready():
        await _advance(view.session, interaction, view.action, view.section)
        return
    await interaction.response.edit_message(view=view)


async def _advance(
    session: Session,
    interaction: discord.Interaction,
    action: Action,
    section: Optional[Section] = None,
) -> None:
    """Everything the picks were for: the are-you-sure, or the command itself."""
    if action.confirm:
        view = ConfirmScreen(session, action, section)
        await interaction.response.edit_message(embed=view.embed(), view=view)
        return
    await _run(session, interaction, action)


async def _run(session: Session, interaction: discord.Interaction, action: Action) -> None:
    """The last step: hand the command its interaction, or open its modal."""
    gathered = session.gather(action)
    if gathered is None:
        await _fail(interaction, f"Choose {' and '.join(session.missing(action))} first.")
        return
    if action.modal:
        await interaction.response.send_modal(
            _MODALS[action.modal](_modal_title(action, gathered), action, gathered)
        )
        return
    await _call(interaction, action.command, **gathered)


def _avatar_options() -> list[discord.SelectOption]:
    """Every face he has, read off `seasonal_avatar` rather than copied.

    Imported inside the function so a broken `seasonal_avatar` costs this one
    dropdown instead of the whole panel.
    """
    try:
        from cogs.seasonal_avatar import known_keys  # noqa: PLC0415
    except Exception:
        log.debug("[panel] could not read the avatar list", exc_info=True)
        return []
    options = [
        discord.SelectOption(
            label="auto", value="auto", description="Back to following the calendar"
        )
    ]
    options += [discord.SelectOption(label=key, value=key) for key in known_keys()]
    return options[:25]


def _added_avatar_options() -> list[discord.SelectOption]:
    """Only the hand-added ones — the built-ins are rules and cannot be removed."""
    try:
        from cogs.seasonal_avatar import custom_windows  # noqa: PLC0415
    except Exception:
        log.debug("[panel] could not read the added avatars", exc_info=True)
        return []
    return [
        discord.SelectOption(
            label=key, value=key, description=f"{s:%d %b %Y} → {e:%d %b %Y}"[:100]
        )
        for key, s, e in custom_windows()
    ][:25]


class ChannelPick(discord.ui.ChannelSelect):
    def __init__(self, session: Session, row: int) -> None:
        super().__init__(
            placeholder="Channel",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            row=row,
        )
        self.session = session

    async def callback(self, interaction: discord.Interaction) -> None:
        chosen = self.values[0]
        # A ChannelSelect hands back a partial object; the commands behind these
        # buttons want the real thing.
        resolved = interaction.guild.get_channel(chosen.id) if interaction.guild else None
        if not isinstance(resolved, discord.TextChannel):
            await _fail(interaction, "I can't reach that channel.")
            return
        self.session.values["channel"] = resolved
        self.placeholder = f"#{resolved.name}"
        await _picked(self, interaction)


class MemberPick(discord.ui.UserSelect):
    def __init__(self, session: Session, row: int) -> None:
        super().__init__(placeholder="Member", row=row)
        self.session = session

    async def callback(self, interaction: discord.Interaction) -> None:
        chosen = self.values[0]
        # A UserSelect can hand back a plain User for someone who has left. Every
        # command behind these buttons wants a Member, so it is resolved here and
        # refused now rather than blowing up downstream.
        member = interaction.guild.get_member(chosen.id) if interaction.guild else None
        if member is None:
            await _fail(interaction, f"{chosen} isn't in the server any more.")
            return
        self.session.values["member"] = member
        self.placeholder = member.display_name
        await _picked(self, interaction)


def _event_options(guild: discord.Guild) -> list[discord.SelectOption]:
    """Events that haven't started, soonest first."""
    coming = sorted(
        (e for e in guild.scheduled_events if e.status is discord.EventStatus.scheduled),
        key=lambda e: e.start_time,
    )
    return [
        discord.SelectOption(
            label=e.name[:100], value=str(e.id), description=f"{e.start_time:%d %b %Y}"
        )
        for e in coming[:25]
    ]


class ChoicePick(discord.ui.Select):
    """A dropdown whose answer is shown by its label rather than its value."""

    def __init__(self, session: Session, kind: str, row: int) -> None:
        options, placeholder = {
            "event": lambda: (_event_options(session.member.guild), "Which event"),
            "every": lambda: (
                [discord.SelectOption(label=text, value=str(n)) for n, text in
                 ((1, "every week"), (2, "every 2 weeks"), (4, "every 4 weeks"))],
                "How far apart",
            ),
            "times": lambda: (
                [discord.SelectOption(label=f"{n} more", value=str(n)) for n in range(1, 9)],
                "How many more",
            ),
        }[kind]()
        super().__init__(
            placeholder=placeholder,
            options=options or [discord.SelectOption(label="nothing coming up", value="-")],
            disabled=not options,
            row=row,
        )
        self.session = session
        self.kind = kind

    async def callback(self, interaction: discord.Interaction) -> None:
        chosen = self.values[0]
        self.session.values[self.kind] = chosen
        self.placeholder = next((o.label for o in self.options if o.value == chosen), chosen)
        await _picked(self, interaction)


class ListPick(discord.ui.Select):
    """A fixed list of strings — the avatar keys, in both directions."""

    def __init__(self, session: Session, kind: str, row: int) -> None:
        options = _avatar_options() if kind == "avatar" else _added_avatar_options()
        placeholder = "Which picture" if kind == "avatar" else "Which added one"
        empty = (
            "no pictures found" if kind == "avatar" else "nothing has been added yet"
        )
        super().__init__(
            placeholder=placeholder,
            options=options or [discord.SelectOption(label=empty, value="-")],
            disabled=not options,
            row=row,
        )
        self.session = session
        self.kind = kind

    async def callback(self, interaction: discord.Interaction) -> None:
        self.session.values[self.kind] = self.values[0]
        self.placeholder = self.values[0]
        await _picked(self, interaction)


class MinutePick(discord.ui.Select):
    """How long. Values come back as strings; the Pick's `cast` turns the int
    into whatever the command wants."""

    def __init__(self, session: Session, row: int) -> None:
        super().__init__(
            placeholder="How long",
            options=[
                discord.SelectOption(label=_minute_word(m), value=str(m))
                for m in _MINUTE_CHOICES
            ],
            row=row,
        )
        self.session = session

    async def callback(self, interaction: discord.Interaction) -> None:
        minutes = int(self.values[0])
        self.session.values["minutes"] = minutes
        self.placeholder = _minute_word(minutes)
        await _picked(self, interaction)


# ── the private screens ───────────────────────────────────────────────────────

class Screen(discord.ui.View):
    """Base for every ephemeral screen. Locks itself to whoever opened it.

    The message is ephemeral, so nobody else can see the buttons in the first
    place — the check is for the day that stops being true rather than for today.
    """

    def __init__(self, session: Session) -> None:
        super().__init__(timeout=SESSION_TIMEOUT)
        self.session = session

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.session.member.id:
            await _fail(interaction, "That isn't your panel.")
            return False
        # A screen stays open after a role is taken away, so ask again each press.
        if not may_open(interaction.user):
            await _fail(interaction, DENY)
            return False
        return True

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        log.exception("[panel] %s failed", type(item).__name__, exc_info=error)
        await _fail(interaction, "That didn't go through.")


class BackButton(discord.ui.Button):
    """One step back, not all the way out.

    A pick screen came from a drawer, so Back returns to that drawer; a drawer
    came from home, or from the drawer above it. Abandoning a half-made choice
    should not also lose the buttons you were choosing between.
    """

    def __init__(
        self, session: Session, row: int, section: Optional[Section] = None
    ) -> None:
        super().__init__(label="Back", emoji="⬅️", style=discord.ButtonStyle.secondary, row=row)
        self.session = session
        self.section = section

    async def callback(self, interaction: discord.Interaction) -> None:
        view: Screen = (
            SectionScreen(self.session, self.section)
            if self.section is not None
            else HomeScreen(self.session)
        )
        await interaction.response.edit_message(embed=view.embed(), view=view)


class ActionButton(discord.ui.Button):
    """A button that stands for a command, or for one of the two flows.

    Pressing one starts that command's own flow — its picks, then its
    are-you-sure, then its modal — and each step spends exactly one interaction,
    because a callback must be handed an unanswered one. Where there is nothing
    to ask, this click *is* the command's click and it replies in its own voice.

    The picks are cleared on the way in. A dropdown only appears after a press,
    so a remembered value would be an invisible one.
    """

    def __init__(
        self, session: Session, action: Action, row: int, section: Optional[Section] = None
    ) -> None:
        super().__init__(label=action.label, emoji=action.emoji, style=action.style, row=row)
        self.session = session
        self.action = action
        self.section = section

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.action.parked:
            # Kept in place on purpose: the button is right, the thing on the
            # other end of it isn't ready. Saying so beats grey (which reads as
            # "not for you") and beats deleting it (which loses the note).
            await interaction.response.send_message(
                f"⏸️ {self.action.parked}", ephemeral=True
            )
            return
        if not _passes(self.action.gate, interaction.user):
            await _fail(interaction, DENY)
            return
        self.session.values.clear()
        if self.action.opens:
            await _FLOWS[self.action.opens](self.session, interaction, self.section)
            return
        if self.action.picks:
            view = PickScreen(self.session, self.action, self.section)
            await interaction.response.edit_message(embed=view.embed(), view=view)
            return
        await _advance(self.session, interaction, self.action, self.section)


class PickScreen(Screen):
    """One button's questions, on their own screen.

    `ready()` is the auto-advance rule: when every required pick is answered and
    there is nothing optional left to decide, the last dropdown carries straight
    on into the command. An optional pick means only you know when you're done,
    so those get a Continue button instead.
    """

    def __init__(
        self, session: Session, action: Action, section: Optional[Section] = None
    ) -> None:
        super().__init__(session)
        self.action = action
        self.section = section

        row = 0
        for pick in action.picks:
            if pick.kind == "channel":
                self.add_item(ChannelPick(session, row))
            elif pick.kind == "member":
                self.add_item(MemberPick(session, row))
            elif pick.kind == "minutes":
                self.add_item(MinutePick(session, row))
            elif pick.kind in ("event", "every", "times"):
                self.add_item(ChoicePick(session, pick.kind, row))
            else:
                self.add_item(ListPick(session, pick.kind, row))
            row += 1

        if self._optional:
            self.add_item(ContinueButton(session, action, section, row))
        self.add_item(BackButton(session, row, section))

    @property
    def _optional(self) -> bool:
        return any(not p.required for p in self.action.picks)

    def ready(self) -> bool:
        """True when the picks can carry themselves into the command."""
        return not self._optional and not self.session.missing(self.action)

    def embed(self) -> discord.Embed:
        need = " and ".join(
            _KIND_WORD[p.kind] for p in self.action.picks if p.required
        )
        spare = " and ".join(
            _KIND_WORD[p.kind] for p in self.action.picks if not p.required
        )
        body = [self.action.blurb] if self.action.blurb else []
        body.append(
            f"Choose {need}, then Continue — {spare} is optional."
            if spare else f"Choose {need}."
        )
        return discord.Embed(
            title=f"{self.action.emoji} {self.action.label}",
            description="\n\n".join(body),
            colour=COLOUR,
        )


class ContinueButton(discord.ui.Button):
    """Only on the screens that can't know when you've finished picking."""

    def __init__(
        self, session: Session, action: Action, section: Optional[Section], row: int
    ) -> None:
        super().__init__(label="Continue", emoji="➡️", style=discord.ButtonStyle.primary, row=row)
        self.session = session
        self.action = action
        self.section = section

    async def callback(self, interaction: discord.Interaction) -> None:
        missing = self.session.missing(self.action)
        if missing:
            await _fail(interaction, f"Choose {' and '.join(missing)} first.")
            return
        await _advance(self.session, interaction, self.action, self.section)


class ConfirmScreen(Screen):
    """The one gate in front of the actions that are hard to take back."""

    def __init__(
        self, session: Session, action: Action, section: Optional[Section] = None
    ) -> None:
        super().__init__(session)
        self.action = action
        self.section = section
        # Confirming spends the interaction on the command, so this screen can't
        # also grey itself out — one interaction, one response. The flag is what
        # stops a second press re-running something slow and irreversible that
        # gave no visible sign of having started.
        self._spent = False

    def embed(self) -> discord.Embed:
        return discord.Embed(
            title=f"{self.action.emoji} {self.action.label}",
            description=self.action.confirm or "",
            colour=COLOUR_DANGER,
        )

    @discord.ui.button(label="Do it", emoji="✅", style=discord.ButtonStyle.danger)
    async def go(self, interaction: discord.Interaction, _b: discord.ui.Button) -> None:
        if self._spent:
            await _fail(interaction, "Already done — press Back and start again to repeat it.")
            return
        self._spent = True
        await _run(self.session, interaction, self.action)

    @discord.ui.button(label="Never mind", emoji="✖️", style=discord.ButtonStyle.secondary)
    async def nope(self, interaction: discord.Interaction, _b: discord.ui.Button) -> None:
        view: Screen = (
            SectionScreen(self.session, self.section)
            if self.section is not None
            else HomeScreen(self.session)
        )
        await interaction.response.edit_message(embed=view.embed(), view=view)


class SectionScreen(Screen):
    """A drawer: its sub-drawers, its buttons, then Back. Nothing else."""

    def __init__(
        self, session: Session, section: Section, origin: Optional[Section] = None
    ) -> None:
        super().__init__(session)
        self.section = section
        self.origin = origin

        subs = session.panel.visible_subs(section, session.member)
        allowed = session.panel.visible_actions(section, session.member)
        # Sub-drawers first: they are the bigger step, and putting them under the
        # buttons hides them below the fold.
        for index, sub in enumerate(subs):
            self.add_item(SectionButton(session, sub, index // 5, section))
        offset = len(subs)
        for index, action in enumerate(allowed):
            self.add_item(ActionButton(session, action, (offset + index) // 5, section))
        self.add_item(BackButton(session, (offset + len(allowed)) // 5, origin))

    def embed(self) -> discord.Embed:
        """Title, the drawer's own warning if it has one, then a line per button.

        This is the *only* screen that explains anything, and that is the point:
        by the time you are here you have already said which handful of things
        you are choosing between. Only what you can press is described — the
        list is built off `visible_actions`, the same call that builds the
        buttons, so a drawer never explains something that isn't there.
        """
        body: list[str] = []
        if self.section.blurb:
            body.append(self.section.blurb)
            body.append("")
        for sub in self.session.panel.visible_subs(self.section, self.session.member):
            body.append(
                f"{sub.emoji} **{sub.label}** — "
                f"{sub.blurb or f'{len(sub.actions)} more inside.'}"
            )
        for action in self.session.panel.visible_actions(self.section, self.session.member):
            body.append(f"{action.emoji} **{action.label}** — {self._describe(action)}")
        return discord.Embed(
            title=f"{self.section.emoji} {self.section.label}",
            description="\n".join(body)[:4000] or None,
            colour=COLOUR,
        )

    def _describe(self, action: Action) -> str:
        """The action's own line, or the live command's description behind it.

        The fallback is there so an `Action` added without a blurb still says
        something rather than printing an em dash and nothing, and it reads off
        the tree rather than a copy, for the same reason the buttons call the
        real callback.
        """
        if action.blurb:
            return action.blurb
        if not action.command:
            return "Opens its own screen."
        cmd = _find_command(
            self.session.panel.bot, action.command, self.session.member.guild
        )
        text = (cmd.description or "").strip() if cmd else ""
        return text or f"Runs /{action.command}."


class CatalogueButton(discord.ui.Button):
    def __init__(self, session: Session, row: int) -> None:
        super().__init__(label="Slash Commands", emoji="📖", style=BUTTON_STYLE, row=row)
        self.session = session

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(
            embed=await _catalogue_embed(interaction, self.session.panel), ephemeral=True
        )


class SectionButton(discord.ui.Button):
    """Opens a drawer. `origin` is set when the drawer is inside another one, so
    Back from it lands where you came from rather than at home.

    Not `parent`: `discord.ui.Item.parent` is a read-only property from 2.6
    onwards, and assigning it raises.
    """

    def __init__(
        self, session: Session, section: Section, row: int, origin: Optional[Section] = None
    ) -> None:
        super().__init__(
            label=section.label, emoji=section.emoji, style=BUTTON_STYLE, row=row
        )
        self.session = session
        self.section = section
        self.origin = origin

    async def callback(self, interaction: discord.Interaction) -> None:
        # The session survives navigation — a fresh one per screen would lose the
        # channel you picked on the way in.
        view = SectionScreen(self.session, self.section, self.origin)
        await interaction.response.edit_message(embed=view.embed(), view=view)


class HomeScreen(Screen):
    """The drawers, the one loose button, and the catalogue. Labels only.

    Creating an event sits out here rather than in a drawer of its own: a drawer
    holding one button is a click that asks a question with one answer, and this
    is the thing staff press most.
    """

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self._sections = [
            s for s in session.panel.sections
            if session.panel.section_visible(s, session.member)
        ]
        count = 0
        for section in self._sections:
            self.add_item(SectionButton(session, section, count // 5))
            count += 1
        for action in session.panel.visible_home_actions(session.member):
            self.add_item(ActionButton(session, action, count // 5))
            count += 1
        self.add_item(CatalogueButton(session, count // 5))

    def embed(self) -> discord.Embed:
        return discord.Embed(title=PANEL_TITLE, colour=COLOUR)
