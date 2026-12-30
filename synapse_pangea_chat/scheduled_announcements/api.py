"""``/_synapse/client/pangea/v1/scheduled_announcements``: a course's admins
keep announcements for a later time.

The caller's own token, and course admin re-checked on every request, as the
invitation routes do (``student_invitations.api``); a stranger gets the same
answer whether or not the course or the row exists. For a row that exists, the
course and the chat always come from the row. Every action names the version on
the caller's screen and is refused when someone else acted first.

Nothing here logs a message's text, a file's name or a person's name.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any, Callable, Dict, List, Optional, Tuple

from canonicaljson import encode_canonical_json
from synapse.api.errors import SynapseError
from synapse.events.utils import validate_canonicaljson

from synapse_pangea_chat.scheduled_announcements.sender import (
    CHANGED,
    AnnouncementsChats,
    AnnouncementSender,
)
from synapse_pangea_chat.scheduled_announcements.store import (
    LATE,
    NOT_SENT,
    SENDING,
    WAITING,
    Row,
    ScheduledAnnouncementStore,
    announcement_view,
)
from synapse_pangea_chat.student_invitations.api import (
    FORBIDDEN,
    NOT_FOUND,
    CourseAdmins,
    CourseRooms,
    Result,
    _bad,
    _conflict,
    _count,
    _future_ms,
    _string,
    valid_room_id,
)
from synapse_pangea_chat.student_invitations.claim import now_ms

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.scheduled_announcements.api"
)

MSGTYPES = ("m.text", "m.image", "m.file")
MAX_MESSAGES = 11
MAX_MESSAGES_BYTES = 128 * 1024
MAX_WAITING = 50

_BAD_MESSAGES = _bad(
    f"'messages' must be 1 to {MAX_MESSAGES} text, image or file messages,"
    f" {MAX_MESSAGES_BYTES // 1024} KB in all"
)
_INVALID_SEND_AT: Result = (
    400,
    {
        "error": "'send_at_ms' must be a future time within 366 days",
        "errcode": "ORG.PANGEA.INVALID_SEND_AT",
    },
)
_NOT_WRITER: Result = (
    403,
    {"error": "Only the writer can edit it", "errcode": "ORG.PANGEA.NOT_WRITER"},
)
_CHANGED = _conflict("ORG.PANGEA.CHANGED", "The announcement has changed")
_NOT_IN_CHAT = _conflict("ORG.PANGEA.NOT_IN_CHAT", "The writer is not in the chat")
_NOT_ANNOUNCEMENTS_CHAT = _conflict(
    "ORG.PANGEA.NOT_ANNOUNCEMENTS_CHAT",
    "The chat is not this course's Announcements chat",
)
_TOO_MANY_WAITING = _conflict(
    "ORG.PANGEA.TOO_MANY_WAITING", f"{MAX_WAITING} announcements are waiting already"
)


def parse_messages(value: Any) -> Optional[List[Dict[str, Any]]]:
    """The message contents to post, or None when they could not be."""
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_MESSAGES:
        return None
    for message in value:
        if (
            not isinstance(message, dict)
            or message.get("msgtype") not in MSGTYPES
            or not isinstance(message.get("body"), str)
        ):
            return None
    try:
        # What Synapse refuses in any event, so refused now, not at its time.
        validate_canonicaljson(value)
        size = len(encode_canonical_json(value))
    # silent-ok: validation only - the caller answers 400
    except (SynapseError, ValueError):
        return None
    return value if size <= MAX_MESSAGES_BYTES else None


def _can_go_out(row: Row) -> bool:
    """Whether it can still be sent, moved or edited."""
    return row["state"] == WAITING or (
        row["state"] == NOT_SENT and row["reason"] == LATE
    )


class ScheduledAnnouncementHandlers:
    def __init__(
        self,
        store: ScheduledAnnouncementStore,
        admins: CourseAdmins,
        rooms: CourseRooms,
        chats: AnnouncementsChats,
        sender: AnnouncementSender,
        now: Callable[[], int] = now_ms,
    ) -> None:
        self._store = store
        self._admins = admins
        self._rooms = rooms
        self._chats = chats
        self._sender = sender
        self._now = now

    async def _course(self, caller: str, args: Any) -> Tuple[Optional[str], Result]:
        """The course a request acts on, or the refusal to answer."""
        if not isinstance(args, dict):
            return None, _bad("Request body must be a JSON object")
        course = valid_room_id(args.get("room_id"))
        if course is None:
            return None, _bad("'room_id' must be a valid Matrix room ID")
        if not await self._admins.is_course_admin(course, caller):
            return None, (403, FORBIDDEN)
        return course, (200, {})

    async def _row(self, caller: str, body: Any) -> Tuple[Optional[Row], Result]:
        """The row an action names, as the caller last saw it, or the refusal."""
        course, refusal = await self._course(caller, body)
        if course is None:
            return None, refusal
        ident, version = _string(body.get("id")), _count(body.get("version"))
        if ident is None or version is None:
            return None, _bad("'id' and 'version' are required")
        row = await self._store.get(ident)
        if row is None or row["course_room_id"] != course:
            return None, (404, NOT_FOUND)
        if row["version"] != version:
            return None, _CHANGED
        return row, (200, {})

    async def list(self, caller: str, query: Any) -> Result:
        course, refusal = await self._course(caller, query)
        if course is None:
            return refusal
        rows = await self._store.in_course(course)
        return 200, {"announcements": [announcement_view(row) for row in rows]}

    async def add(self, caller: str, body: Any) -> Result:
        """Kept only if it could be sent now, so what would fail at its time
        is refused while the teacher is there to see it."""
        course, refusal = await self._course(caller, body)
        if course is None:
            return refusal
        chat = valid_room_id(body.get("chat_room_id"))
        if chat is None:
            return _bad("'chat_room_id' must be a valid Matrix room ID")
        messages = parse_messages(body.get("messages"))
        if messages is None:
            return _BAD_MESSAGES
        now = self._now()
        send_at = _future_ms(body.get("send_at_ms"), now)
        if send_at is None:
            return _INVALID_SEND_AT
        if not await self._chats.is_announcements_chat(course, chat):
            return _NOT_ANNOUNCEMENTS_CHAT
        if await self._rooms.membership(chat, caller) != "join":
            return _NOT_IN_CHAT
        if await self._store.waiting_in(course) >= MAX_WAITING:
            return _TOO_MANY_WAITING
        row = {
            "id": secrets.token_urlsafe(16),
            "course_room_id": course,
            "chat_room_id": chat,
            "writer": caller,
            "messages": messages,
            "send_at_ms": send_at,
            "state": WAITING,
            "reason": None,
            "version": 1,
            "created_at_ms": now,
            "claimed_at_ms": None,
        }
        await self._store.add(row)
        logger.info(
            "scheduled announcement %s kept: course=%s messages=%d",
            row["id"],
            course,
            len(messages),
        )
        return 200, announcement_view(row)

    async def change(self, caller: str, body: Any) -> Result:
        """A new time, from any admin, or new messages, from the writer."""
        row, refusal = await self._row(caller, body)
        if row is None:
            return refusal
        time, messages = body.get("send_at_ms"), body.get("messages")
        if (time is None) == (messages is None):
            return _bad("Give exactly one of 'send_at_ms' and 'messages'")
        if not _can_go_out(row):
            return _CHANGED
        changes: Dict[str, Any]
        if messages is not None:
            if row["writer"] != caller:
                return _NOT_WRITER
            parsed = parse_messages(messages)
            if parsed is None:
                return _BAD_MESSAGES
            changes = {"messages": parsed}
        else:
            send_at = _future_ms(time, self._now())
            if send_at is None:
                return _INVALID_SEND_AT
            if (
                row["state"] != WAITING
                and await self._store.waiting_in(row["course_room_id"]) >= MAX_WAITING
            ):
                return _TOO_MANY_WAITING
            changes = {"send_at_ms": send_at, "state": WAITING, "reason": None}
        changed = await self._store.change(row, **changes)
        if changed is None:
            return _CHANGED
        logger.info(
            "scheduled announcement %s changed: %s", row["id"], ", ".join(changes)
        )
        return 200, announcement_view(changed)

    async def send(self, caller: str, body: Any) -> Result:
        """Send it now, by the same steps as at its time."""
        row, refusal = await self._row(caller, body)
        if row is None:
            return refusal
        if not _can_go_out(row):
            return _CHANGED
        outcome, kept = await self._sender.send(row)
        if outcome == CHANGED:
            return _CHANGED
        if kept is None:
            return 200, {"outcome": outcome}
        return 200, {"outcome": outcome, "announcement": announcement_view(kept)}

    async def delete(self, caller: str, body: Any) -> Result:
        row, refusal = await self._row(caller, body)
        if row is None:
            return refusal
        if row["state"] == SENDING or not await self._store.delete(row):
            return _CHANGED
        logger.info("scheduled announcement %s deleted", row["id"])
        return 200, {}
