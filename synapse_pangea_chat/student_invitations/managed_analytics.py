"""A managed student shares their analytics with the course's admins without
being asked (pangeachat/.github#799, managed-accounts "Graduation"): a
Protected course always requires analytics access, and joining it is the
agreement.

The app grants on a join it makes itself, but a student is also joined, and
managed, by the server: a claim, a teacher's grant, an existing member's
answer, the team managing them. So whenever management starts, or a managed
student rejoins, the module grants the same cohort the course toggle grants
(``grant_instructor_analytics_access``) into the student's analytics room for
the course language, the one their profile names, as the dashboard reads it.
A student with no such room yet shares when the app creates it, through the
toggle, which a Protected course always has on.

Each invite it sends is marked with the course, so graduation takes this share
back whenever it was made (``graduation.py``)."""

from __future__ import annotations

import logging
from typing import Any, Callable, Mapping

from synapse.api.constants import EventTypes

from synapse_pangea_chat.analytics_forward.consent import (
    COURSE_PLAN_TYPE,
    course_language,
    profile_analytics_rooms,
)
from synapse_pangea_chat.analytics_push_suppression import ANALYTICS_ROOM_TYPE
from synapse_pangea_chat.grant_instructor_analytics_access.grant_instructor_analytics_access import (
    SHARED_WHILE_MANAGED_BY,
    InstructorGrant,
)
from synapse_pangea_chat.student_invitations.report import report_failure
from synapse_pangea_chat.student_invitations.store import GRADUATED, MANAGED

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.student_invitations.managed_analytics"
)


class ManagedAnalyticsShare:
    def __init__(
        self,
        api: Any,
        store: Any,
        graduated: Callable[[str, Mapping[str, int]], None],
    ) -> None:
        self._api = api
        self._store = store
        # Runs graduation's effects again (``Graduation.later``).
        self._graduated = graduated
        self._main = api._hs.get_datastores().main
        self._state = api._hs.get_storage_controllers().state
        self._grant = InstructorGrant(api)

    def later(self, room_id: str, user_id: str) -> None:
        self._api.run_as_background_process(
            "pangea_managed_analytics_share", self.share, room_id, user_id
        )

    async def share(self, room_id: str, user_id: str) -> None:
        """Grant the course's instructors access to the analytics of
        ``user_id``, managed by ``room_id``. Never raises: a failure is
        reported, and the next start or rejoin retries it."""
        try:
            await self._share(room_id, user_id)
        except Exception as error:
            report_failure("managed analytics share", error, room=room_id, user=user_id)

    async def _share(self, room_id: str, user_id: str) -> None:
        # Read now, in the background: a graduation since shares nothing.
        record = await self._store.managed_record(user_id, room_id)
        if record is None or record["status"] != MANAGED:
            return
        plan = await self._state.get_current_state_event(room_id, COURSE_PLAN_TYPE, "")
        language = course_language(plan.content if plan is not None else None)
        if not language:
            # Without a course language every analytics room the student has
            # would match, and sharing other languages is not the agreement.
            logger.warning("Managed analytics share: no course language in %s", room_id)
            return
        profiles = await self._main.get_profile_data_for_users([user_id])
        rooms = profile_analytics_rooms(profiles.get(user_id), language)
        if not rooms:
            logger.info(
                "Managed analytics share: no analytics room yet for %s", room_id
            )
            return
        for analytics in rooms:
            create = await self._state.get_current_state_event(
                analytics, EventTypes.Create, ""
            )
            # The endpoint's own checks: a profile can name a room copied from
            # another account.
            if (
                create is None
                or create.sender != user_id
                or create.content.get("type") != ANALYTICS_ROOM_TYPE
            ):
                logger.warning(
                    "Managed analytics share: profile names a room not the "
                    "student's own analytics room (course %s)",
                    room_id,
                )
                continue
            _, errors = await self._grant.grant(
                room_id, analytics, user_id, marks={SHARED_WHILE_MANAGED_BY: room_id}
            )
            for error in errors:
                report_failure(
                    "managed analytics share",
                    RuntimeError(error["error"]),
                    room=analytics,
                    user=error["user_id"],
                )
        # Graduated while the grant ran: graduation may have read the room
        # before this grant's joins, so its effects run again, which take
        # back every invite marked for this course.
        record = await self._store.managed_record(user_id, room_id)
        if record is not None and record["status"] == GRADUATED:
            self._graduated(room_id, {user_id: record["graduated_at_ms"]})
