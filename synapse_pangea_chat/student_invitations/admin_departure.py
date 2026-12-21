"""A course admin who stops being one leaves the students' analytics rooms a
course's share put them in (synapse-pangea-chat#482).

A course shares a student's analytics with its admins by joining them to the
student's own analytics room: the managed share of a Protected course
(``managed_analytics.py``) and the course toggle the student's app answers
(``grant_instructor_analytics_access``). Each marks the student's invite with
the course. When an admin leaves the course, is removed or banned from it, or
is demoted below admin, they leave each such room, unless they still
administer a course the student is in or managed by: the same rule as a
student leaving a course (course-analytics-access, "Leaving stops the
sharing").

Nothing else is touched: the student, the course's other admins, and anyone
the student let in themselves (an allowed request, or an invite with no
course's mark, which is every toggle share made before toggle invites were
marked). The departing admin leaves as themselves, so the student's own
standing in the room never matters."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Mapping, Optional, Tuple

from synapse.api.constants import EventTypes
from synapse.util.async_helpers import Linearizer

from synapse_pangea_chat.analytics_push_suppression import ANALYTICS_ROOM_TYPE
from synapse_pangea_chat.blocked_join_gate import set_membership
from synapse_pangea_chat.bot_user_ids import is_probable_bot_user_id
from synapse_pangea_chat.course_member_emails.members import (
    COURSE_ADMIN_POWER_LEVEL,
    effective_power_levels,
)
from synapse_pangea_chat.grant_instructor_analytics_access.grant_instructor_analytics_access import (
    ALLOWED_BY_STUDENT,
    REQUIRED_BY_COURSE,
    SHARED_WHILE_MANAGED_BY,
)
from synapse_pangea_chat.moderation.courses import power_level
from synapse_pangea_chat.student_invitations.protected import (
    invite_behind,
    prior_member,
)
from synapse_pangea_chat.student_invitations.report import report_failure

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.student_invitations.admin_departure"
)

SPACE_ROOM_TYPE = "m.space"
# The marks a course's share writes on the student's invite, each naming the
# course.
COURSE_SHARE_MARKS = (SHARED_WHILE_MANAGED_BY, REQUIRED_BY_COURSE)
StateMap = Mapping[Tuple[str, str], Any]


def no_longer_admin(
    old: Optional[Mapping[str, Any]], new: Mapping[str, Any]
) -> List[str]:
    """The users the old power levels name at course admin level who are
    below it in the new ones: lowered, or taken off the list. A creator's
    power never changes with the event (``managed_analytics.newly_admin``)."""
    users = old.get("users") if old is not None else None
    named = (
        sorted(u for u in users if isinstance(u, str))
        if isinstance(users, Mapping)
        else []
    )
    before = effective_power_levels(named, old, set())
    now = effective_power_levels(named, new, set())
    return [
        u
        for u in named
        if before[u] >= COURSE_ADMIN_POWER_LEVEL > now[u]
        and not is_probable_bot_user_id(u)
    ]


def course_share(invite: Any, student: str) -> Optional[str]:
    """The course whose share this invite is: one the student sent, marked
    by a course and not an allowed request. None for any other invite."""
    if invite is None or invite.sender != student:
        return None
    content = invite.content
    if content.get(ALLOWED_BY_STUDENT) is True:
        return None
    for mark in COURSE_SHARE_MARKS:
        course = content.get(mark)
        if isinstance(course, str) and course:
            return course
    return None


def _is_space(state: StateMap) -> bool:
    create = state.get((EventTypes.Create, ""))
    return create is not None and create.content.get("type") == SPACE_ROOM_TYPE


class AdminDeparture:
    """The ``on_new_event`` callback, on the main process only, as the
    managed share's own hooks are."""

    def __init__(self, api: Any, store: Any, admins: Any) -> None:
        self._api = api
        self._store = store
        # Course admin as the routes decide it (``ModuleCourseAdmins``).
        self._admins = admins
        self._main = api._hs.get_datastores().main
        # A demotion and a removal together each scan the admin's rooms: one
        # at a time, so the second reads the first's leaves.
        self._lock = Linearizer("pangea_admin_departure", clock=api._hs.get_clock())

    async def on_new_event(self, event: Any, state: StateMap) -> None:
        """Awaited for every event: decides from the event and the state
        Synapse already read, and hands the work to the background. Never
        raises into event persistence: a failure is reported."""
        try:
            self._hand_off(event, state)
        except Exception as error:
            report_failure("analytics unshare", error, room=event.room_id)

    def _hand_off(self, event: Any, state: StateMap) -> None:
        if event.type == EventTypes.PowerLevels:
            if event.get_state_key() == "" and _is_space(state):
                self._api.run_as_background_process(
                    "pangea_admin_departure_levels", self.demoted, event
                )
            return
        if event.type != EventTypes.Member or not isinstance(event.state_key, str):
            return
        user_id = event.state_key
        if (
            event.content.get("membership") in ("leave", "ban")
            and self._api.is_mine(user_id)
            and not is_probable_bot_user_id(user_id)
            and _is_space(state)
            # A leave keeps the level, so it still says they were an admin. A
            # level lowered first is the power level event's to handle.
            and power_level(state, user_id) >= COURSE_ADMIN_POWER_LEVEL
        ):
            self._api.run_as_background_process(
                "pangea_admin_departure_member", self.left, event
            )

    async def left(self, event: Any) -> None:
        """A course admin's leave, removal or ban. Never raises: a failure is
        reported."""
        try:
            prior = await prior_member(self._main, event)
        except Exception as error:
            report_failure("analytics unshare", error, room=event.room_id)
            return
        # Only a joined member is a course admin.
        if prior is None or prior.content.get("membership") != "join":
            return
        await self.unshare(event.room_id, event.state_key)

    async def demoted(self, event: Any) -> None:
        """A course's power levels changed: each local user they lower from
        course admin. Never raises: a failure is reported."""
        try:
            prior_id = event.unsigned.get("replaces_state")
            prior = (
                await self._main.get_event(prior_id, allow_none=True)
                if isinstance(prior_id, str)
                else None
            )
            if prior is None:
                return
            lowered = [
                u
                for u in no_longer_admin(prior.content, event.content)
                if self._api.is_mine(u)
            ]
        except Exception as error:
            report_failure("analytics unshare", error, room=event.room_id)
            return
        for user_id in lowered:
            await self.unshare(event.room_id, user_id)

    async def unshare(self, course: str, user_id: str) -> None:
        """``user_id`` leaves each student's analytics room a course's share
        put them in, for a student ``course`` shares or for ``course``'s own
        share, unless another course they administer still shares that
        student. Never raises: each room's failure is reported and the rest
        go on."""
        async with self._lock.queue(user_id):
            try:
                # Admin again (rejoined, raised again) by the time this runs.
                if await self._admins.is_course_admin(course, user_id):
                    return
                # An account being deleted: Synapse parts it from every room
                # itself, and leaving alongside it only collides.
                if await self._main.get_user_deactivated_status(user_id):
                    return
                shares, spaces = await self._shares_and_spaces(user_id)
            except Exception as error:
                report_failure("analytics unshare", error, room=course, user=user_id)
                return
            for room_id, student, shared_by in shares:
                try:
                    if await self._still_shared(
                        course, user_id, student, shared_by, spaces
                    ):
                        continue
                    await set_membership(
                        self._api, user_id, user_id, room_id, "leave", ratelimit=False
                    )
                    logger.info(
                        "Analytics unshare: a departed admin of %s left %s",
                        course,
                        room_id,
                    )
                except Exception as error:
                    report_failure(
                        "analytics unshare", error, room=room_id, user=user_id
                    )

    async def _shares_and_spaces(
        self, user_id: str
    ) -> Tuple[List[Tuple[str, str, str]], List[str]]:
        """Of the rooms ``user_id`` is joined or invited to: the students'
        analytics rooms a course's share let them into, as (room, student,
        course), and the spaces they are joined to."""
        rooms = await self._main.get_rooms_for_local_user_where_membership_is(
            user_id, ["join", "invite"]
        )
        shares: List[Tuple[str, str, str]] = []
        spaces: List[str] = []
        for room in sorted(rooms, key=lambda r: r.room_id):
            state = await self._api.get_room_state(
                room.room_id,
                [(EventTypes.Create, ""), (EventTypes.Member, user_id)],
            )
            create = state.get((EventTypes.Create, ""))
            if create is None:
                continue
            kind = create.content.get("type")
            if kind == SPACE_ROOM_TYPE and room.membership == "join":
                spaces.append(room.room_id)
            # Their own analytics room: nobody invites themselves.
            if kind != ANALYTICS_ROOM_TYPE or create.sender == user_id:
                continue
            member = state.get((EventTypes.Member, user_id))
            if member is None or member.content.get("membership") not in (
                "join",
                "invite",
            ):
                continue
            shared_by = course_share(
                await invite_behind(self._main, member), create.sender
            )
            if shared_by is not None:
                shares.append((room.room_id, create.sender, shared_by))
        return shares, spaces

    async def _still_shared(
        self,
        course: str,
        user_id: str,
        student: str,
        shared_by: str,
        spaces: List[str],
    ) -> bool:
        """Whether ``user_id`` keeps their place in ``student``'s analytics
        room: the departure is not about this student (``course`` neither
        made this share nor shares the student), or they still administer a
        course the student is in or managed by."""
        managing = (await self._store.managing_courses([student])).get(student, [])
        sharing: Dict[str, bool] = {}

        async def shares(room_id: str) -> bool:
            if room_id not in sharing:
                sharing[room_id] = room_id in managing or (
                    await self._membership(student, room_id) == "join"
                )
            return sharing[room_id]

        if shared_by != course and not await shares(course):
            return True
        for space in spaces:
            if await shares(space) and await self._admins.is_course_admin(
                space, user_id
            ):
                return True
        return False

    async def _membership(self, user_id: str, room_id: str) -> Optional[str]:
        membership, _ = await self._main.get_local_current_membership_for_user_in_room(
            user_id, room_id
        )
        return membership
