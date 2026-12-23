"""The one follower that keeps course admins in the rooms that share with them
(#482): it reads Synapse's room state changes in order from a stored position,
as Synapse's own user directory does, one change at a time. The position moves
only past a change that is done, so a restart picks up where it stopped.

``CourseShare`` reads the state as it is when a change is handled, not as the
change left it, and every step can be repeated.

While something is briefly down the follower keeps its place and tries again
with a growing wait, and reports it."""

from __future__ import annotations

import logging
from itertools import groupby
from typing import Any, Dict, Optional, Sequence

from synapse_pangea_chat.analytics_forward.consent import COURSE_PLAN_TYPE
from synapse_pangea_chat.bot_user_ids import is_probable_bot_user_id
from synapse_pangea_chat.course_share.share import (
    ENDED,
    JOIN,
    LEAVE,
    CourseShare,
    Share,
    counts_as_course,
    knocks_for,
)
from synapse_pangea_chat.course_share.store import COURSE_SHARE
from synapse_pangea_chat.delete_user.only_teacher import sole_teacher
from synapse_pangea_chat.joined_via import HistoryUnreadable, rejoin_via
from synapse_pangea_chat.moderation.log_safety import error_site, report_failure
from synapse_pangea_chat.student_invitations.rooms import named_admins

logger = logging.getLogger("synapse.module.synapse_pangea_chat.course_share")

CREATE = "m.room.create"
MEMBER = "m.room.member"
POWER_LEVELS = "m.room.power_levels"
FOLLOWED = frozenset({MEMBER, POWER_LEVELS, COURSE_SHARE})

BATCH = 100
#: The pause between reads, so a busy homeserver costs a few reads a second
#: rather than one per event.
BUSY_PAUSE_SECONDS = 0.25
#: A missed wake-up waits no longer than this.
POLL_SECONDS = 30
MAX_BACKOFF_SECONDS = 60.0


def standing_changes(before: Any, after: Any) -> Dict[str, bool]:
    """Everyone whom new power levels made an admin of the course or stopped
    being one, and whether they were admin before."""
    was, now = named_admins(before), named_admins(after)
    return {user: user in was for user in was ^ now}


class CourseShareFollower:
    """Constructed on the main process only."""

    def __init__(self, api: Any, share: CourseShare) -> None:
        self._api = api
        self._share = share
        self._store = share.store
        self._main = api._hs.get_datastores().main
        self._position: Optional[int] = None
        self._failures = 0
        self._running = False
        self._woken = False
        # As the user directory: told when the stream moves, not of an event
        # that an earlier one, still being saved, keeps from being read.
        api._hs.get_notifier().add_replication_callback(self.wake)
        api.delayed_background_call(0, self.poll, desc="pangea_course_share_start")
        api.looping_background_call(
            self.poll,
            POLL_SECONDS * 1000,
            desc="pangea_course_share_poll",
            # This process, whichever one runs Synapse's background tasks.
            run_on_all_instances=True,
        )

    async def poll(self) -> None:
        self.wake()

    def wake(self) -> None:
        self._woken = True
        if not self._running:
            self._running = True
            self._api.run_as_background_process("pangea_course_share", self._drain)

    async def _drain(self) -> None:
        try:
            while self._woken:
                self._woken = False
                try:
                    if await self._step():
                        self._woken = True
                except Exception as error:
                    self._woken = True
                    await self._api.sleep(self._backoff(error))
                    continue
                self._failures = 0
                await self._api.sleep(BUSY_PAUSE_SECONDS)
        finally:
            self._running = False

    def _backoff(self, error: Exception) -> float:
        self._failures += 1
        # Type and site, not a traceback: Sentry would ship each frame's
        # locals, which hold Matrix ids.
        logger.warning(
            "Course share follower stopped at %s (%s) at %s; retrying",
            self._position,
            type(error).__name__,
            error_site(error),
        )
        report_failure(
            "course_share.follower_failed",
            "the course share follower is not moving; new course admins wait "
            "for their students and former ones keep them",
            error,
        )
        return min(MAX_BACKOFF_SECONDS, 2.0 ** min(self._failures - 1, 6))

    async def _step(self) -> bool:
        """Handle the next batch of changes. Whether more are waiting."""
        head = self._main.get_room_max_stream_ordering()
        if self._position is None:
            self._position = await self._store.start(head)
        if self._position > head:
            logger.warning(
                "Course share follower is ahead of the stream (%d > %d)",
                self._position,
                head,
            )
            await self._move(head)
        if self._position == head:
            return False
        reached, deltas = await self._main.get_partial_current_state_deltas(
            self._position, head, BATCH
        )
        for stream_id, group in groupby(deltas, key=lambda delta: delta.stream_id):
            changes = list(group)
            if await self._was_course(changes):
                await self._course_deleted(changes[0].room_id, changes)
                await self._move(stream_id)
            elif any([await self._handle(delta) for delta in changes]):
                await self._move(stream_id)
        await self._move(reached)
        return reached < head

    async def _move(self, position: int) -> None:
        if position != self._position:
            await self._store.save(position)
            self._position = position

    async def _was_course(self, changes: Sequence[Any]) -> bool:
        """Whether these changes, which came together, are a course going. When
        a room's last member leaves, however it was deleted, Synapse drops its
        whole state at once, its creation too, naming everyone it ever had as a
        member. A purge deletes the events but not these changes."""
        return counts_as_course(
            {
                (change.event_type, change.state_key): await self._event(
                    change.prev_event_id
                )
                for change in changes
                if change.event_id is None
                and change.event_type in (CREATE, COURSE_PLAN_TYPE)
            }
        )

    async def _course_deleted(self, course: str, changes: Sequence[Any]) -> None:
        people = {change.state_key for change in changes if change.event_type == MEMBER}
        await self._share.course_deleted(
            course,
            frozenset(
                person
                for person in people
                if self._api.is_mine(person) and not is_probable_bot_user_id(person)
            ),
        )

    async def _handle(self, delta: Any) -> bool:
        """Whether the change was one to follow."""
        if delta.event_type not in FOLLOWED:
            return False
        if delta.event_type == COURSE_SHARE:
            was, now = [
                Share.read(event) if event is not None else ENDED
                for event in (
                    await self._event(delta.prev_event_id),
                    await self._event(delta.event_id),
                )
            ]
            if was.by is None and now.by is None and was.asked != now.asked:
                # A request, or its denial, moves nobody.
                return True
            await self._share.record_changed(
                delta.state_key, delta.room_id, was.also | now.also
            )
            return True
        if delta.event_type == MEMBER and (
            await self._share.is_analytics_room(delta.room_id)
        ):
            return await self._knock_removed(delta)
        if not await self._share.is_course(delta.room_id):
            return False
        before = await self._event(delta.prev_event_id)
        after = await self._event(delta.event_id)
        if delta.event_type == MEMBER:
            await self._member_changed(delta, before, after)
        elif delta.state_key == "":
            changed = standing_changes(
                before.content if before is not None else {},
                after.content if after is not None else {},
            )
            for person, was_admin in sorted(changed.items()):
                await self._share.standing_changed(delta.room_id, person, was_admin)
        return True

    async def _knock_removed(self, delta: Any) -> bool:
        """Whether the change was somebody's knock on the analytics room for a
        course being removed by another: the student, whose older app denies a
        request that way."""
        course = knocks_for(await self._event(delta.prev_event_id))
        after = await self._event(delta.event_id)
        if (
            course is None
            or after is None
            or after.content.get("membership") != LEAVE
            or after.sender == delta.state_key
        ):
            return False
        await self._share.knock_denied(
            course, delta.room_id, after.sender, after.origin_server_ts
        )
        return True

    async def _member_changed(self, delta: Any, before: Any, after: Any) -> None:
        course, person = delta.room_id, delta.state_key
        was, now = (
            event is not None and event.content.get("membership") == JOIN
            for event in (before, after)
        )
        if (
            was == now
            or not self._api.is_mine(person)
            or is_probable_bot_user_id(person)
        ):
            return
        if now:
            if await self._share.is_admin(course, person) and (
                await self._join_keeps_role(course, person, after)
            ):
                await self._share.standing_changed(course, person)
            else:
                await self._share.member_joined(course, after)
            return
        if after is not None and after.sender == person:
            await self._share.member_left(course, person, after.origin_server_ts)
        # The power levels keep an admin's entry after they leave.
        await self._share.standing_changed(
            course, person, await self._share.has_admin_level(course, person)
        )

    async def _join_keeps_role(self, course: str, person: str, join: Any) -> bool:
        """Whether the admin who just joined stays one. Whoever comes back is
        a Member, but their old level is live until ``rejoin_as_member``
        lowers it, and must open no student's room meanwhile. It keeps the
        role a join through the instructor path grants, and the one of a
        course's only teacher. A level set after the join is its own change."""
        try:
            returning, instructor = await rejoin_via(self._main, join)
        # silent-ok: rejoin_as_member reports it and leaves the role as it is
        except HistoryUnreadable as error:
            logger.warning(
                "Course share: %s's role in %s stands: %s", person, course, error
            )
            return True
        return (
            not returning or instructor or await sole_teacher(self._api, course, person)
        )

    async def _event(self, event_id: Optional[str]) -> Optional[Any]:
        """None for no event, and for one a deleted room took with it."""
        if event_id is None:
            return None
        return await self._main.get_event(event_id, allow_none=True)
