"""The default-chat sync's own join of a course member to the course's
Announcements chat, which the Protected course controls let past "Course
chats and sessions" (synapse-pangea-chat#463): only admins post in
Announcements, so a managed student stays able to read what their teachers
send while the course's chats are off.

A leaf module, so ``student_invitations.controls`` and
``course_default_chats`` can both read it without importing each other.
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Any, Iterator, Optional, Tuple

# The client's mark for Announcements, on the alias localpart
# (client: SpaceConstants.announcementsChatAlias).
ANNOUNCEMENTS_ALIAS_PREFIX = "announcementsChat"

# Set only by the module's own code around one membership change, for one
# user and one room. Contextvars follow the await chain, so the value is seen
# inside that change's spam checks and nowhere else; a client's request never
# runs under it (the pattern of blocked_join_gate.server_initiated_entry).
_entry: contextvars.ContextVar[Optional[Tuple[str, str]]] = contextvars.ContextVar(
    "pangea_announcements_entry", default=None
)


def is_announcements_alias(alias: Any) -> bool:
    """Whether an alias such as ``#announcementsChat_x_1:server`` marks an
    Announcements chat: the client's prefix on the localpart."""
    if not isinstance(alias, str) or not alias.startswith("#"):
        return False
    return alias[1:].split(":", 1)[0].startswith(ANNOUNCEMENTS_ALIAS_PREFIX)


@contextmanager
def announcements_entry(user_id: str, room_id: str) -> Iterator[None]:
    """The enclosed membership changes are the sync putting ``user_id`` into
    the Announcements chat ``room_id``."""
    token = _entry.set((user_id, room_id))
    try:
        yield
    finally:
        _entry.reset(token)


def is_announcements_entry(user_id: str, room_id: str) -> bool:
    """Whether the change being checked is the sync's entry of ``user_id``
    into ``room_id``."""
    return _entry.get() == (user_id, room_id)
