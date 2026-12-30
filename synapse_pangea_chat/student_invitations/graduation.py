"""What graduating from a Protected course does to the student's rooms
(pangeachat/.github#799, managed-accounts "Graduation"), once the record is
graduated. The graduated record already lifts this course's controls (another
managing course keeps its own), so the student takes part again in the other
courses they stayed in. In each of the course's rooms the student is joined to,
their power level is set below sending: the history stays readable, not
changeable. Their analytics share with the course ends, unless the student gave
it themselves by allowing an admin's request (``course_share``). The app offers
the existing share flow. Membership and bans are never changed. Graduating from
the last managing course ends a course's suspension of the account
(``suspension.py``).

A graduate who joins the course again is managed again, and ``regained``
gives back what graduation took: the read-only level in the course's rooms."""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from synapse.api.constants import EventTypes
from synapse.util.async_helpers import Linearizer
from synapse.util.frozenutils import unfreeze

from synapse_pangea_chat.moderation.courses import (
    SPACE_CHILD_EVENT_TYPE,
    ChatCourses,
    links_child,
    power_level,
)
from synapse_pangea_chat.public_courses.select_state_sender import (
    select_state_sender,
)
from synapse_pangea_chat.student_invitations.report import report_failure
from synapse_pangea_chat.student_invitations.store import GRADUATED, MANAGED


def _int(value: Any, default: int = 0) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return default


def _below_sending(content: Mapping[str, Any]) -> int:
    events = content.get("events")
    levels = [_int(v) for v in events.values()] if isinstance(events, Mapping) else []
    defaults = [
        _int(content.get("events_default")),
        _int(content.get("state_default"), 50),
    ]
    return min(defaults + levels) - 1


def read_only(
    content: Mapping[str, Any], user_id: str, current: int
) -> Optional[Dict[str, Any]]:
    """The power levels with ``user_id`` one below sending any event, state
    or not; None when they already are."""
    below = _below_sending(content)
    if current <= below:
        return None
    users = content.get("users")
    users = dict(users) if isinstance(users, Mapping) else {}
    return {**content, "users": {**users, user_id: below}}


def writable(content: Mapping[str, Any], user_id: str) -> Optional[Dict[str, Any]]:
    """The power levels without the read-only level ``read_only`` gave
    ``user_id``, so they have the level any member joining has; None when
    theirs is any other, which someone chose, or the room's levels changed
    since."""
    users = content.get("users")
    if not isinstance(users, Mapping) or user_id not in users:
        return None
    level = users[user_id]
    if not isinstance(level, int) or isinstance(level, bool):
        return None
    if level != _below_sending(content):
        return None
    return {**content, "users": {u: v for u, v in users.items() if u != user_id}}


class Graduation:
    def __init__(
        self,
        api: Any,
        admins: Any,
        store: Any,
        suspensions: Any = None,
        course_share: Any = None,
    ) -> None:
        self._api = api
        # Ends what being managed shared (``CourseShare.graduated``).
        self._course_share = course_share
        # Ends a course's suspension once no course manages the student
        # (``suspension.py``).
        self._suspensions = suspensions
        self._store = store
        self._main = api._hs.get_datastores().main
        self._admins = admins
        self._courses = ChatCourses.from_homeserver(api._hs)
        # The power levels are a whole-event read-modify-write: two
        # graduations in one room must not each restore the other's student.
        self._levels = Linearizer("pangea_graduation_levels", clock=api._hs.get_clock())

    def later(self, room_id: str, graduated: Mapping[str, int]) -> None:
        self._api.run_as_background_process(
            "pangea_protected_graduation", self.apply, room_id, dict(graduated)
        )

    async def apply(self, room_id: str, graduated: Mapping[str, int]) -> None:
        """For each graduated student and when they graduated. Each step of
        each student is reported on failure and the rest go on. Every step is
        idempotent, so a retried graduation repairs what failed."""
        for user_id, graduated_at_ms in sorted(graduated.items()):
            try:
                rooms = sorted(await self._main.get_rooms_for_user(user_id))
                # A student promoted to the course's admin keeps their level.
                admin = await self._admins.is_course_admin(room_id, user_id)
            except Exception as error:
                report_failure("graduation", error, room=room_id, user=user_id)
                continue
            for room in rooms:
                try:
                    owners = await self._courses.for_room(
                        room, self._courses.position_now()
                    )
                    if room_id in owners and not admin:
                        await self._read_only(room, user_id, room_id)
                except Exception as error:
                    report_failure("graduation", error, room=room, user=user_id)
            if self._course_share is not None:
                try:
                    await self._course_share.graduated(
                        room_id, user_id, graduated_at_ms
                    )
                except Exception as error:
                    report_failure("graduation", error, room=room_id, user=user_id)
            if self._suspensions is not None:
                try:
                    await self._suspensions.after_graduation(room_id, user_id)
                except Exception as error:
                    report_failure("graduation", error, room=room_id, user=user_id)

    def regained(self, room_id: str, user_id: str) -> None:
        self._api.run_as_background_process(
            "pangea_protected_regained", self.restore, room_id, user_id
        )

    async def _status_is(self, course: str, user_id: str, status: str) -> bool:
        record = await self._store.managed_record(user_id, course)
        return record is not None and record["status"] == status

    async def restore(self, room_id: str, user_id: str) -> None:
        """Management of a student by the course started: a graduate joining
        it again sends again in the course and its chats, which graduation
        made read-only; for anyone else there is nothing to give back. Each
        room is reported on failure and the rest go on. Each room's step and
        graduation's run one at a time and read the record inside, so
        whichever comes last leaves the level the record now asks for."""
        try:
            children = await self._api.get_room_state(
                room_id, [(SPACE_CHILD_EVENT_TYPE, None)]
            )
        except Exception as error:
            report_failure("regained management", error, room=room_id, user=user_id)
            return
        rooms = [room_id] + sorted(
            key
            for kind, key in children
            if kind == SPACE_CHILD_EVENT_TYPE and links_child(children, key)
        )
        for room in rooms:
            try:
                # The rooms graduation made read-only: the course's own, as
                # ``ChatCourses`` reads ownership, linked both ways.
                owners = await self._courses.for_room(
                    room, self._courses.position_now()
                )
                if room_id not in owners:
                    continue
                async with self._levels.queue(room):
                    if await self._status_is(room_id, user_id, MANAGED):
                        await self._writable(room, user_id)
            except Exception as error:
                report_failure("regained management", error, room=room, user=user_id)

    async def _writable(self, room_id: str, user_id: str) -> None:
        state = await self._api.get_room_state(room_id, [(EventTypes.PowerLevels, "")])
        levels = state.get((EventTypes.PowerLevels, ""))
        content = writable(
            unfreeze(levels.content) if levels is not None else {}, user_id
        )
        if content is None:
            return
        await self._send_levels(room_id, content)

    async def _read_only(self, room_id: str, user_id: str, course: str) -> None:
        async with self._levels.queue(room_id):
            # Managed again by a join since: nothing to make read-only.
            if await self._status_is(course, user_id, GRADUATED):
                await self._demote(room_id, user_id)

    async def _demote(self, room_id: str, user_id: str) -> None:
        state = await self._api.get_room_state(
            room_id, [(EventTypes.Create, ""), (EventTypes.PowerLevels, "")]
        )
        levels = state.get((EventTypes.PowerLevels, ""))
        content = read_only(
            unfreeze(levels.content) if levels is not None else {},
            user_id,
            power_level(state, user_id),
        )
        if content is None:
            return
        await self._send_levels(room_id, content)

    async def _send_levels(self, room_id: str, content: Dict[str, Any]) -> None:
        sender = await select_state_sender(self._api, room_id, EventTypes.PowerLevels)
        if sender is None:
            raise RuntimeError(f"no member can change the power levels of {room_id}")
        await self._api.create_and_send_event_into_room(
            {
                "type": EventTypes.PowerLevels,
                "room_id": room_id,
                "sender": sender,
                "state_key": "",
                "content": content,
            }
        )
