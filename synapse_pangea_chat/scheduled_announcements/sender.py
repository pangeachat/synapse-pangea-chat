"""Posting each announcement when its time comes.

Once a minute, one process goes through every row that is due, oldest first,
and each once. There is no limit on how many: the invitations' 20 a minute
protects the mail server, and nothing here is emailed. Posts go one after
another, each waited for, so the server keeps serving chats between them.

A row is claimed before anything is posted. A crash can therefore lose an
announcement, which the teacher is then shown, but can never post one twice.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional, Protocol, Tuple, cast

from synapse.api.constants import EventTypes
from synapse.api.errors import SynapseError
from synapse.metrics.background_process_metrics import run_as_background_process

from synapse_pangea_chat.moderation.compat import (
    background_process_args,
    looping_call_interval,
)
from synapse_pangea_chat.push_rules_writer import writes_push_rules
from synapse_pangea_chat.scheduled_announcements.store import (
    CHAT_CHANGED,
    CHECK,
    LATE,
    NOT_ADMIN,
    NOT_SENT,
    REFUSED,
    SENDING,
    WAITING,
    Row,
    ScheduledAnnouncementStore,
)
from synapse_pangea_chat.student_invitations.api import CourseAdmins
from synapse_pangea_chat.student_invitations.claim import now_ms
from synapse_pangea_chat.student_invitations.report import report_failure

logger = logging.getLogger("synapse.module.synapse_pangea_chat.scheduled_announcements")

TICK_SECONDS = 60
LATE_MS = 60 * 60 * 1000
STUCK_MS = 10 * 60 * 1000

# What sending one row came to.
SENT = "sent"
KEPT = "kept"
CHANGED = "changed"


class AnnouncementsChats(Protocol):
    async def is_announcements_chat(self, course: str, chat: str) -> bool: ...


class StoppedMidSend(Exception):
    """The server stopped between claiming an announcement and finishing it."""


class AnnouncementSender:
    def __init__(
        self,
        api: Any,
        store: ScheduledAnnouncementStore,
        admins: CourseAdmins,
        chats: AnnouncementsChats,
        now: Callable[[], int] = now_ms,
    ) -> None:
        self._api = api
        self._store = store
        self._admins = admins
        self._chats = chats
        self._now = now
        self._running = False

    def start(self) -> None:
        # One process looks, as for scheduled invitations: the push rules
        # writer is the instance every deployment has exactly one of.
        if not writes_push_rules(self._api):
            return
        homeserver = self._api._hs
        homeserver.get_clock().looping_call(
            cast(Any, run_as_background_process),
            cast(Any, looping_call_interval(TICK_SECONDS)),
            *background_process_args(
                homeserver, "pangea_scheduled_announcements", self.run_due
            ),
        )

    async def run_due(self) -> None:
        # A long queue can outlast the minute: the next look waits for it.
        if self._running:
            return
        self._running = True
        try:
            # Lateness is judged against this moment, so waiting its turn in a
            # long queue never makes a row late.
            began = self._now()
            stuck = await self._store.give_up_sending(began - STUCK_MS)
            if stuck:
                report_failure("scheduled announcement", StoppedMidSend(), count=stuck)
            for ident in await self._store.due(began):
                await self._send_due(ident, began)
        except Exception as error:
            report_failure("scheduled announcements look", error)
        finally:
            self._running = False

    async def _send_due(self, ident: str, began: int) -> None:
        try:
            row = await self._store.get(ident)
            # Deleted, sent or moved since the look began.
            if row is None or row["state"] != WAITING or row["send_at_ms"] > began:
                return
            if began - row["send_at_ms"] > LATE_MS:
                await self._not_sent(row, LATE)
                return
            await self.send(row)
        except Exception as error:
            # A check that failed leaves the row waiting for the next look; a
            # failure after the claim leaves it `sending`, which becomes `check`.
            report_failure("scheduled announcement", error, announcement=ident)

    async def send(self, row: Row) -> Tuple[str, Optional[Row]]:
        """Post one row as its writer: ``SENT``, or ``KEPT`` with the row as it
        now is, or ``CHANGED`` when someone else acted on it first."""
        course, chat, writer = row["course_room_id"], row["chat_room_id"], row["writer"]
        if not await self._admins.is_course_admin(course, writer):
            return await self._not_sent(row, NOT_ADMIN)
        if not await self._chats.is_announcements_chat(course, chat):
            return await self._not_sent(row, CHAT_CHANGED)
        # The claim: the last step before the first post.
        claimed = await self._store.change(
            row, state=SENDING, reason=None, claimed_at_ms=self._now()
        )
        if claimed is None:
            return CHANGED, None
        posted = 0
        try:
            for content in claimed["messages"]:
                await self._api.create_and_send_event_into_room(
                    {
                        "type": EventTypes.Message,
                        "room_id": chat,
                        "sender": writer,
                        "content": content,
                    }
                )
                posted += 1
        except Exception as error:
            report_failure(
                "scheduled announcement post",
                error,
                announcement=row["id"],
                posted=posted,
            )
            # Only an outright refusal of the first message proves that nothing
            # was posted. Anything else may have been, so a person has to look.
            if (
                posted == 0
                and isinstance(error, SynapseError)
                and 400 <= error.code < 500
            ):
                return await self._not_sent(claimed, REFUSED)
            return _kept(await self._store.change(claimed, state=CHECK))
        try:
            await self._store.delete_sent(row["id"])
        except Exception as error:
            # It is in the chat. The row stays `sending` and becomes `check`.
            report_failure("scheduled announcement sent", error, announcement=row["id"])
        logger.info("scheduled announcement %s sent: course=%s", row["id"], course)
        return SENT, None

    async def _not_sent(self, row: Row, reason: str) -> Tuple[str, Optional[Row]]:
        logger.info("scheduled announcement %s not sent: %s", row["id"], reason)
        return _kept(await self._store.change(row, state=NOT_SENT, reason=reason))


def _kept(row: Optional[Row]) -> Tuple[str, Optional[Row]]:
    return (KEPT, row) if row is not None else (CHANGED, None)
