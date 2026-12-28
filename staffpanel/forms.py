"""The staff panel's pop-up forms.
"""
from __future__ import annotations

import logging
from typing import Any

import discord

from staffpanel.core import (
    Action,
    SESSION_TIMEOUT,
    _call,
    _fail,
)

log = logging.getLogger("cozy.admin_panel")


# ── modals ────────────────────────────────────────────────────────────────────
#
# Every modal's submit interaction is unanswered, which is what lets it be
# handed straight to `_call`. None of them answer it themselves. `gathered` is
# whatever the dropdowns and the action's static kwargs already produced.

class _Modal(discord.ui.Modal):
    def __init__(self, title: str, action: Action, gathered: dict[str, Any]) -> None:
        super().__init__(title=title[:45], timeout=SESSION_TIMEOUT)
        self.action = action
        self.gathered = gathered

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.exception("[panel] %s failed", type(self).__name__, exc_info=error)
        await _fail(interaction, "That didn't go through.")


class PurgeModal(_Modal):
    """How many. Typing a number *is* the confirmation, which is why Purge has
    no separate are-you-sure screen in front of it."""

    amount = discord.ui.TextInput(
        label="How many messages?", placeholder="1–200", max_length=3, required=True
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = str(self.amount.value).strip()
        if not raw.isdigit() or not 1 <= int(raw) <= 200:
            await _fail(interaction, "That needs to be a number from 1 to 200.")
            return
        await _call(interaction, self.action.command, amount=int(raw), **self.gathered)


class ReasonModal(_Modal):
    """Why. The member came from the dropdown behind this."""

    reason = discord.ui.TextInput(
        label="What for? They will see this.", style=discord.TextStyle.paragraph,
        max_length=400, required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _call(
            interaction, self.action.command, reason=str(self.reason.value).strip(), **self.gathered
        )


class NumberModal(_Modal):
    """Which warning. The member came from the dropdown behind this."""

    number = discord.ui.TextInput(
        label="Warning number, from Member history", placeholder="12", max_length=8, required=True
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = str(self.number.value).strip().lstrip("#")
        if not (raw.isascii() and raw.isdigit()):
            await _fail(interaction, "That needs to be the number shown in Member history.")
            return
        await _call(interaction, self.action.command, number=int(raw), **self.gathered)


class BirthdayModal(_Modal):
    """The date. The member came from the dropdown behind this."""

    date = discord.ui.TextInput(
        label="Their birthday (DD/MM)", placeholder="05/09", max_length=5, required=True
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # Not validated here: `/birthday add` parses it with the same
        # `_valid_ddmm` that `/birthday set` uses, and says no in its own words.
        # A second opinion in here is a second thing to keep in step.
        await _call(
            interaction, self.action.command, date=str(self.date.value).strip(), **self.gathered
        )


_MODALS: dict[str, type[_Modal]] = {
    "purge": PurgeModal,
    "reason": ReasonModal,
    "number": NumberModal,
    "birthday": BirthdayModal,
}


def _modal_title(action: Action, gathered: dict[str, Any]) -> str:
    """Name the target in the title, so the modal is its own confirmation."""
    for value in gathered.values():
        if isinstance(value, (discord.TextChannel, discord.Thread)):
            return f"{action.label} in #{value.name}"
        if isinstance(value, discord.Member):
            return f"{action.label}: {value.display_name}"
    return action.label


class AvatarAddModal(discord.ui.Modal, title="Add an avatar"):
    """Name it and date it; the picture comes next.

    Everything here is checked *before* the upload is asked for — being told the
    window is taken should not cost you a photo. The checks are
    `seasonal_avatar`'s own, so the modal cannot disagree with the store.
    """

    name = discord.ui.TextInput(
        label="Name it", placeholder="anniversary", max_length=24, required=True
    )
    start = discord.ui.TextInput(
        label="First day up (DD/MM/YYYY)", placeholder="24/12/2026", required=True
    )
    end = discord.ui.TextInput(
        label="Last day up (DD/MM/YYYY)", placeholder="26/12/2026", required=True
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            from cogs.seasonal_avatar import (  # noqa: PLC0415
                AvatarError, check_key, check_window, parse_day,
            )
        except Exception:
            await _fail(interaction, "The avatar cog isn't loaded right now.")
            return

        try:
            key = check_key(str(self.name.value))
            first = parse_day(str(self.start.value))
            last = parse_day(str(self.end.value))
            check_window(first, last, ignore=key)
        except AvatarError as exc:
            await _fail(interaction, str(exc))
            return

        cog = interaction.client.get_cog("SeasonalAvatar")
        if cog is None:
            await _fail(interaction, "The avatar cog isn't loaded right now.")
            return
        # It answers this interaction itself and then waits for the picture.
        await cog.await_custom_upload(interaction, key, first, last)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.exception("[panel] avatar modal failed", exc_info=error)
        await _fail(interaction, "That didn't go through.")
