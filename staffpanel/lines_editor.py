"""The staff panel's editor for the lines Mittens picks at random.
"""
from __future__ import annotations

import logging
from typing import Optional

import discord

from common import lines as lines_registry
from staffpanel.core import (
    BUTTON_STYLE,
    COLOUR,
    COLOUR_DANGER,
    LINES_PER_PAGE,
    LINES_PREVIEW,
    SESSION_TIMEOUT,
    Section,
    Session,
    _fail,
    _shorten,
)
from staffpanel.forms import (
    AvatarAddModal,
)
from staffpanel.screens import (
    BackButton,
    Screen,
)

log = logging.getLogger("cozy.admin_panel")


# ── his own lines ─────────────────────────────────────────────────────────────
#
# A small editor for `common/lines.py`: the pools he picks his wording from,
# with the coded version as the default and edits kept on the volume, so they
# survive a deploy.
#
# Editing is one line at a time rather than one big text box. A modal input caps
# at 4000 characters and the status pool alone is over 3000, so "paste the whole
# thing back" cannot be the only way in — and one line at a time is also what
# makes a typo cost one line rather than ninety-seven.

def _line_pages(key: str) -> list[list[tuple[int, str]]]:
    """The pool cut into pages of (index, line), index counted from the whole."""
    rows = list(enumerate(lines_registry.pool(key)))
    return [rows[i:i + LINES_PER_PAGE] for i in range(0, len(rows), LINES_PER_PAGE)] or [[]]


class PoolSelect(discord.ui.Select):
    def __init__(self, session: Session, origin: Optional[Section], row: int) -> None:
        options = [
            discord.SelectOption(
                label=_shorten(pool.label, 100),
                value=pool.key,
                description=_shorten(
                    f"{len(lines_registry.pool(pool.key))} lines · {pool.where}", 100
                ),
                emoji="✏️" if lines_registry.is_overridden(pool.key) else None,
            )
            for pool in lines_registry.pools()[:25]
        ]
        super().__init__(
            placeholder="Which lines?",
            options=options or [discord.SelectOption(label="nothing registered", value="-")],
            disabled=not options,
            row=row,
        )
        self.session = session
        self.origin = origin

    async def callback(self, interaction: discord.Interaction) -> None:
        view = PoolScreen(self.session, self.values[0], origin=self.origin)
        await interaction.response.edit_message(embed=view.embed(), view=view)


class LinesScreen(Screen):
    """Every pool, with the edited ones marked."""

    def __init__(self, session: Session, origin: Optional[Section] = None) -> None:
        super().__init__(session)
        self.origin = origin
        self.add_item(PoolSelect(session, origin, 0))
        self.add_item(BackButton(session, 1, origin))

    def embed(self) -> discord.Embed:
        rows = []
        for pool in lines_registry.pools():
            mark = " ✏️ *edited*" if lines_registry.is_overridden(pool.key) else ""
            rows.append(
                f"**{pool.label}** — {len(lines_registry.pool(pool.key))} lines · "
                f"{pool.where}{mark}"
            )
        return discord.Embed(
            title="✒️ Mittens' custom lines",
            description=(
                "What he says, and where. Pick a set to read it, change it, or add "
                "to it — edits are live immediately and survive a redeploy.\n"
                "**Everything he picks at random is in this list.** Fixed labels and "
                "one-off messages are still in the code.\n\n"
                + "\n".join(rows)
            )[:4000],
            colour=COLOUR,
        )


class PoolScreen(Screen):
    """One pool: the lines, and what you can do to them."""

    def __init__(
        self, session: Session, key: str, page: int = 0, origin: Optional[Section] = None
    ) -> None:
        super().__init__(session)
        self.key = key
        self.origin = origin
        self.pages = _line_pages(key)
        self.page = max(0, min(page, len(self.pages) - 1))

        row = 0
        if len(self.pages) > 1:
            self.add_item(
                PageButton(session, key, self.page - 1, "◀", self.page == 0, row, origin)
            )
            self.add_item(
                PageButton(
                    session, key, self.page + 1, "▶",
                    self.page >= len(self.pages) - 1, row, origin,
                )
            )
            row = 1
        self.add_item(LineActionButton(session, key, self.page, "add", "Add a line", "➕", row, origin))
        self.add_item(LineActionButton(session, key, self.page, "edit", "Edit a line", "✏️", row, origin))
        self.add_item(LineActionButton(session, key, self.page, "remove", "Remove a line", "🗑️", row, origin))
        if lines_registry.is_overridden(key):
            self.add_item(ResetLinesButton(session, key, row, origin))
        self.add_item(BackToListButton(session, origin, row + 1))

    def embed(self) -> discord.Embed:
        pool = lines_registry.get_pool(self.key)
        title = pool.label if pool else self.key
        rows = self.pages[self.page]
        body = "\n".join(
            f"**{index + 1}.** {_shorten(line, LINES_PREVIEW)}" for index, line in rows
        ) or "*Nothing here yet.*"

        total = sum(len(page) for page in self.pages)
        header = [f"{pool.where}." if pool and pool.where else ""]
        if pool:
            header.append(pool.hint())
        header.append(
            "✏️ Edited — Reset puts the original lines back."
            if lines_registry.is_overridden(self.key)
            else "These are the lines as written in the code."
        )

        embed = discord.Embed(
            title=f"✒️ {title}",
            description=("\n".join(x for x in header if x) + f"\n\n{body}")[:4000],
            colour=COLOUR,
        )
        embed.set_footer(
            text=f"{total} line{'s' if total != 1 else ''}"
            + (f" · page {self.page + 1} of {len(self.pages)}" if len(self.pages) > 1 else "")
        )
        return embed


class PageButton(discord.ui.Button):
    """◀ ▶ through a long pool.

    Greyed at the ends rather than wrapping: a list that jumps from the last
    page to the first looks like it lost your place.
    """

    def __init__(
        self, session: Session, key: str, page: int, glyph: str, disabled: bool,
        row: int, origin: Optional[Section],
    ) -> None:
        super().__init__(
            label=glyph, style=discord.ButtonStyle.secondary, disabled=disabled, row=row
        )
        self.session, self.key, self.page, self.origin = session, key, page, origin

    async def callback(self, interaction: discord.Interaction) -> None:
        view = PoolScreen(self.session, self.key, self.page, origin=self.origin)
        await interaction.response.edit_message(embed=view.embed(), view=view)


class LineActionButton(discord.ui.Button):
    """Add opens a modal; edit and remove need a line picked first."""

    def __init__(
        self, session: Session, key: str, page: int, mode: str, label: str, emoji: str,
        row: int, origin: Optional[Section],
    ) -> None:
        super().__init__(
            label=label, emoji=emoji,
            style=discord.ButtonStyle.danger if mode == "remove" else BUTTON_STYLE,
            row=row,
        )
        self.session, self.key, self.page, self.mode = session, key, page, mode
        self.origin = origin

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.mode == "add":
            await interaction.response.send_modal(
                LineModal(self.session, self.key, self.page, origin=self.origin)
            )
            return
        view = LineTargetScreen(self.session, self.key, self.page, self.mode, self.origin)
        await interaction.response.edit_message(embed=view.embed(), view=view)


class LineTargetSelect(discord.ui.Select):
    def __init__(
        self, session: Session, key: str, page: int, mode: str, row: int,
        origin: Optional[Section],
    ) -> None:
        rows = _line_pages(key)[page]
        super().__init__(
            placeholder="Which line?",
            options=[
                discord.SelectOption(
                    label=f"{index + 1}. {_shorten(line, 92)}"[:100], value=str(index)
                )
                for index, line in rows
            ] or [discord.SelectOption(label="nothing on this page", value="-")],
            disabled=not rows,
            row=row,
        )
        self.session, self.key, self.page, self.mode = session, key, page, mode
        self.origin = origin

    async def callback(self, interaction: discord.Interaction) -> None:
        index = int(self.values[0])
        current = lines_registry.pool(self.key)
        if index >= len(current):
            await _fail(interaction, "That line is gone — someone else changed this set.")
            return

        if self.mode == "edit":
            await interaction.response.send_modal(
                LineModal(
                    self.session, self.key, self.page,
                    index=index, current=current[index], origin=self.origin,
                )
            )
            return

        removed = current.pop(index)
        try:
            lines_registry.save(self.key, current)
        except lines_registry.LineError as exc:
            await _fail(interaction, str(exc))
            return
        view = PoolScreen(self.session, self.key, self.page, origin=self.origin)
        await interaction.response.edit_message(embed=view.embed(), view=view)
        await interaction.followup.send(f"Removed: *{_shorten(removed, 200)}*", ephemeral=True)


class LineTargetScreen(Screen):
    def __init__(
        self, session: Session, key: str, page: int, mode: str, origin: Optional[Section]
    ) -> None:
        super().__init__(session)
        self.key, self.page, self.mode, self.origin = key, page, mode, origin
        self.add_item(LineTargetSelect(session, key, page, mode, 0, origin))
        self.add_item(BackToPoolButton(session, key, page, 1, origin))

    def embed(self) -> discord.Embed:
        pool = lines_registry.get_pool(self.key)
        verb = "Edit" if self.mode == "edit" else "Remove"
        return discord.Embed(
            title=f"✒️ {verb} — {pool.label if pool else self.key}",
            description=(
                f"Pick the line to {verb.lower()}. Only this page's lines are listed; "
                "Back, then the arrows, for the rest."
            ),
            colour=COLOUR_DANGER if self.mode == "remove" else COLOUR,
        )


class BackToPoolButton(discord.ui.Button):
    def __init__(
        self, session: Session, key: str, page: int, row: int, origin: Optional[Section]
    ) -> None:
        super().__init__(label="Back", emoji="⬅️", style=discord.ButtonStyle.secondary, row=row)
        self.session, self.key, self.page, self.origin = session, key, page, origin

    async def callback(self, interaction: discord.Interaction) -> None:
        view = PoolScreen(self.session, self.key, self.page, origin=self.origin)
        await interaction.response.edit_message(embed=view.embed(), view=view)


class BackToListButton(discord.ui.Button):
    """Out of one pool and back to the list of them."""

    def __init__(self, session: Session, origin: Optional[Section], row: int) -> None:
        super().__init__(label="Back", emoji="⬅️", style=discord.ButtonStyle.secondary, row=row)
        self.session, self.origin = session, origin

    async def callback(self, interaction: discord.Interaction) -> None:
        view = LinesScreen(self.session, self.origin)
        await interaction.response.edit_message(embed=view.embed(), view=view)


class LineModal(discord.ui.Modal):
    """Add or edit one line. `index` None means add.

    The placeholder rules are enforced by `lines.check` rather than re-stated
    here, so the modal cannot drift from what the registry will accept — and a
    rejection comes back with the line still in your hands, not swallowed.
    """

    def __init__(
        self,
        session: Session,
        key: str,
        page: int,
        *,
        index: Optional[int] = None,
        current: str = "",
        origin: Optional[Section] = None,
    ) -> None:
        pool = lines_registry.get_pool(key)
        super().__init__(
            title=("Edit line" if index is not None else "New line")[:45],
            timeout=SESSION_TIMEOUT,
        )
        self.session, self.key, self.page, self.index = session, key, page, index
        self.origin = origin
        self.text = discord.ui.TextInput(
            label=(pool.label if pool else "Line")[:45],
            style=discord.TextStyle.paragraph,
            default=current or None,
            max_length=lines_registry.MAX_LINE,
            placeholder=(pool.hint().replace("`", "")[:100] if pool else None),
        )
        self.add_item(self.text)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        rows = lines_registry.pool(self.key)
        text = str(self.text)
        try:
            if self.index is None:
                rows.append(text)
            else:
                if self.index >= len(rows):
                    raise lines_registry.LineError("That line is gone — the set changed underneath.")
                rows[self.index] = text
            lines_registry.save(self.key, rows)
        except lines_registry.LineError as exc:
            # The rejection has to say what was wrong with *this* line, and it
            # has to leave the screen alone so nothing looks half-saved.
            await _fail(interaction, str(exc))
            return

        view = PoolScreen(self.session, self.key, self.page, origin=self.origin)
        try:
            await interaction.response.edit_message(embed=view.embed(), view=view)
        except discord.HTTPException:
            await interaction.response.send_message(
                "Saved. Reopen the set to see it.", ephemeral=True
            )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.exception("[panel] line modal failed", exc_info=error)
        await _fail(interaction, "That didn't save.")


class ResetLinesButton(discord.ui.Button):
    def __init__(
        self, session: Session, key: str, row: int, origin: Optional[Section]
    ) -> None:
        super().__init__(label="Reset", emoji="↩️", style=discord.ButtonStyle.danger, row=row)
        self.session, self.key, self.origin = session, key, origin

    async def callback(self, interaction: discord.Interaction) -> None:
        view = ResetLinesScreen(self.session, self.key, self.origin)
        await interaction.response.edit_message(embed=view.embed(), view=view)


class ResetLinesScreen(Screen):
    def __init__(self, session: Session, key: str, origin: Optional[Section]) -> None:
        super().__init__(session)
        self.key, self.origin = key, origin
        self.add_item(BackToPoolButton(session, key, 0, 1, origin))

    def embed(self) -> discord.Embed:
        pool = lines_registry.get_pool(self.key)
        return discord.Embed(
            title=f"↩️ Reset — {pool.label if pool else self.key}",
            description=(
                "Throws away your version and goes back to the "
                f"{len(pool.default) if pool else 0} lines written in the code. "
                "There is no copy of what you typed."
            ),
            colour=COLOUR_DANGER,
        )

    @discord.ui.button(label="Reset it", emoji="↩️", style=discord.ButtonStyle.danger, row=0)
    async def go(self, interaction: discord.Interaction, _b: discord.ui.Button) -> None:
        try:
            lines_registry.reset(self.key)
        except lines_registry.LineError as exc:
            await _fail(interaction, str(exc))
            return
        view = PoolScreen(self.session, self.key, origin=self.origin)
        await interaction.response.edit_message(embed=view.embed(), view=view)


# ── the two buttons that aren't commands ──────────────────────────────────────

async def _flow_lines(
    session: Session, interaction: discord.Interaction, section: Optional[Section]
) -> None:
    view = LinesScreen(session, section)
    await interaction.response.edit_message(embed=view.embed(), view=view)


async def _flow_avatar_add(
    session: Session, interaction: discord.Interaction, section: Optional[Section]
) -> None:
    await interaction.response.send_modal(AvatarAddModal())
