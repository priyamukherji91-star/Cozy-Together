# common/permissions.py
# -*- coding: utf-8 -*-
"""Who may do what, in one place.

Every cog and the staff panel ask here, so a button and the command behind it
can't disagree about who is allowed.
"""
from __future__ import annotations

import discord

from common import ids

STAFF_ROLE_IDS: frozenset[int] = frozenset({ids.MAMA_CAT_ROLE_ID, ids.GHOUL_ROLE_ID})
EVENT_ROLE_IDS: frozenset[int] = STAFF_ROLE_IDS | {ids.EVENT_MANAGER_ROLE_ID}


def role_ids(user: discord.abc.User) -> set[int]:
    return {r.id for r in getattr(user, "roles", [])}


def is_owner(user: discord.abc.User) -> bool:
    return user.id == ids.OWNER_USER_ID


def is_administrator(user: discord.abc.User) -> bool:
    perms = getattr(user, "guild_permissions", None)
    return bool(perms and perms.administrator)


def is_admin(user: discord.abc.User) -> bool:
    """Manage Server or Administrator."""
    perms = getattr(user, "guild_permissions", None)
    return bool(perms and (perms.administrator or perms.manage_guild))


def has_staff_role(user: discord.abc.User) -> bool:
    """Mama Cat or Ghoul. This alone is what moderation asks for.

    Holding Cozy Gremlins as well makes no difference: every member has it.
    """
    return bool(role_ids(user) & STAFF_ROLE_IDS)


def is_staff(user: discord.abc.User) -> bool:
    return has_staff_role(user) or is_admin(user)


def can_run_events(user: discord.abc.User) -> bool:
    return bool(role_ids(user) & EVENT_ROLE_IDS)


def can_shame(user: discord.abc.User) -> bool:
    """Everyone except Fresh Meat. Administrators always can."""
    return is_administrator(user) or ids.FRESH_MEAT_ROLE_ID not in role_ids(user)


def may_open_panel(user: discord.abc.User) -> bool:
    return is_staff(user) or is_owner(user)
