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

An admin added later, by a power level change, gets the same access to every
student the course manages then, so a co-teacher never has to ask (owner,
2026-12-04). Admins already at that level are not granted again. Only a joined
member is a course admin, so one raised while still invited gets it when they
join (synapse#447); any admin's join of the course grants it again, which is
how a share that failed is retried.

Each invite it sends is marked with the course, so graduation takes this share
back whenever it was made (``graduation.py``), and an admin who stops being
one leaves it (``admin_departure.py``)."""

from __future__ import annotations

import logging
from typing import Any, Callable, Iterable, List, Mapping, Optional

from synapse.api.constants import EventTypes

from synapse_pangea_chat.analytics_forward.consent import (
    COURSE_PLAN_TYPE,
    course_language,
    profile_analytics_rooms,
)
from synapse_pangea_chat.analytics_push_suppression import ANALYTICS_ROOM_TYPE
from synapse_pangea_chat.bot_user_ids import is_probable_bot_user_id
from synapse_pangea_chat.course_member_emails.members import (
    COURSE_ADMIN_POWER_LEVEL,
    effective_power_levels,
)
from synapse_pangea_chat.grant_instructor_analytics_access.grant_instructor_analytics_access import (
    SHARED_WHILE_MANAGED_BY,
    InstructorGrant,
)
from synapse_pangea_chat.student_invitations.report import report_failure
from synapse_pangea_chat.student_invitations.store import GRADUATED, MANAGED

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.student_invitations.managed_analytics"
)


def newly_admin(old: Optional[Mapping[str, Any]], new: Mapping[str, Any]) -> List[str]:
    """The users the new power levels put at course admin level who were
    below it in the old ones. Only users the new event names are read: a
    creator's power never changes with the event."""
    users = new.get("users")
    named = (
        sorted(u for u in users if isinstance(u, str))
        if isinstance(users, Mapping)
        else []
    )
    now = effective_power_levels(named, new, set())
    before = effective_power_levels(named, old, set())
    return [
        u
        for u in named
        if now[u] >= COURSE_ADMIN_POWER_LEVEL > before[u]
        and not is_probable_bot_user_id(u)
    ]


class ManagedAnalyticsShare:
    def __init__(
        self,
        api: Any,
        store: Any,
        admins: Any,
        graduated: Callable[[str, Mapping[str, int]], None],
    ) -> None:
        self._api = api
        self._store = store
        # Course admin as the routes decide it (``ModuleCourseAdmins``).
        self._admins = admins
        # Runs graduation's effects again (``Graduation.later``).
        self._graduated = graduated
        self._main = api._hs.get_datastores().main
        self._state = api._hs.get_storage_controllers().state
        self._grant = InstructorGrant(api)

    def later(self, room_id: str, user_id: str) -> None:
        self._api.run_as_background_process(
            "pangea_managed_analytics_share", self.share, room_id, user_id
        )

    def levels_changed(self, event: Any) -> None:
        """A Protected course's power levels changed (``ManagedMembership``)."""
        self._api.run_as_background_process(
            "pangea_managed_analytics_new_admins", self.new_admins, event
        )

    def member_joined(self, room_id: str, user_id: str) -> None:
        """Someone joined a Protected course (``ManagedMembership``)."""
        self._api.run_as_background_process(
            "pangea_managed_analytics_admin_joined",
            self.admin_joined,
            room_id,
            user_id,
        )

    async def admin_joined(self, room_id: str, user_id: str) -> None:
        """Grant ``user_id``, when a course admin of ``room_id``, access to
        the analytics of every student the course manages. Never raises: a
        failure is reported."""
        try:
            if (
                not self._api.is_mine(user_id)
                or is_probable_bot_user_id(user_id)
                or not await self._admins.is_course_admin(room_id, user_id)
            ):
                return
            records = await self._store.managed_in_room(room_id)
        except Exception as error:
            report_failure("managed analytics share", error, room=room_id)
            return
        await self._grant_admins(room_id, records, [user_id])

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
        if not await self._is_managed(room_id, user_id):
            return
        analytics = await self._student_room(room_id, user_id)
        if analytics is None:
            return
        _, errors = await self._grant.grant(
            room_id, analytics, user_id, marks={SHARED_WHILE_MANAGED_BY: room_id}
        )
        self._report(errors, analytics)
        await self._regraduate_if_graduated(room_id, user_id)

    async def new_admins(self, event: Any) -> None:
        """Grant each admin this power level event adds, and only them,
        access to the analytics of every student the course manages. Never
        raises: a failure is reported."""
        room_id = event.room_id
        try:
            prior_id = event.unsigned.get("replaces_state")
            prior = (
                await self._main.get_event(prior_id, allow_none=True)
                if isinstance(prior_id, str)
                else None
            )
            added = newly_admin(
                prior.content if prior is not None else None, event.content
            )
            admins = [
                u
                for u in added
                if self._api.is_mine(u)
                and await self._admins.is_course_admin(room_id, u)
            ]
            if not admins:
                return
            records = await self._store.managed_in_room(room_id)
        except Exception as error:
            report_failure("managed analytics share", error, room=room_id)
            return
        await self._grant_admins(room_id, records, admins)

    async def _grant_admins(
        self,
        room_id: str,
        records: Iterable[Mapping[str, Any]],
        admins: List[str],
    ) -> None:
        """Each of ``admins`` into the analytics room of every student
        ``records`` show managed; one failure does not stop the rest."""
        for record in records:
            student = record["user_id"]
            if record["status"] != MANAGED or student in admins:
                continue
            try:
                await self._share_with(room_id, student, admins)
            except Exception as error:
                report_failure(
                    "managed analytics share", error, room=room_id, user=student
                )

    async def _share_with(
        self, room_id: str, student: str, admins: Iterable[str]
    ) -> None:
        analytics = await self._student_room(room_id, student)
        if analytics is None:
            return
        for admin in admins:
            try:
                await self._grant.force_join_instructor(
                    mx_analytics_room_id=analytics,
                    instructor_id=admin,
                    inviter_id=student,
                    marks={SHARED_WHILE_MANAGED_BY: room_id},
                )
            except Exception as error:
                # The error itself, so the report keeps its type and, for a
                # Matrix error, its status and errcode (SYNAPSE-F3).
                report_failure(
                    "managed analytics share", error, room=analytics, user=admin
                )
        await self._regraduate_if_graduated(room_id, student)

    async def _is_managed(self, room_id: str, user_id: str) -> bool:
        record = await self._store.managed_record(user_id, room_id)
        return record is not None and record["status"] == MANAGED

    async def _student_room(self, room_id: str, user_id: str) -> Optional[str]:
        """The student's own analytics room for the course language, as
        their profile names it; None, logged, when there is none to share."""
        plan = await self._state.get_current_state_event(room_id, COURSE_PLAN_TYPE, "")
        language = course_language(plan.content if plan is not None else None)
        if not language:
            # Without a course language every analytics room the student has
            # would match, and sharing other languages is not the agreement.
            logger.warning("Managed analytics share: no course language in %s", room_id)
            return None
        profiles = await self._main.get_profile_data_for_users([user_id])
        rooms = profile_analytics_rooms(profiles.get(user_id), language)
        if not rooms:
            logger.info(
                "Managed analytics share: no analytics room yet for %s", room_id
            )
            return None
        analytics = rooms[0]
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
            return None
        return analytics

    def _report(self, errors: Iterable[Mapping[str, str]], analytics: str) -> None:
        for error in errors:
            report_failure(
                "managed analytics share",
                RuntimeError(error["error"]),
                room=analytics,
                user=error["user_id"],
            )

    async def _regraduate_if_graduated(self, room_id: str, user_id: str) -> None:
        # Graduated while the grant ran: graduation may have read the room
        # before this grant's joins, so its effects run again, which take
        # back every invite marked for this course.
        record = await self._store.managed_record(user_id, room_id)
        if record is not None and record["status"] == GRADUATED:
            self._graduated(room_id, {user_id: record["graduated_at_ms"]})
