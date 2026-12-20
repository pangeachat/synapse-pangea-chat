"""The only teacher of a course cannot leave it, nor lower her own power
below teacher (#466), as she cannot delete her account (#464,
``only_teacher``).

Refused while no other active teacher would remain, and a leave also while
no other active teacher holds the leaver's level (an owner, 150, leaving only
admins), with the body account delete answers: ``{"errcode": "PANGEA_ONLY_TEACHER", "error": "only_teacher"}``.
A third-party-rules ``check_event_allowed`` callback, so it covers every way
the change is sent, not one endpoint; Synapse passes the ``SynapseError`` it
raises on to the client. A course with no students counts: its only teacher
deletes it rather than leaving it.

Not refused:

- a member who is not a teacher of a course, at no extra cost: the event's
  own room state answers that, and no lock is taken;
- a kick or ban, or a change to someone else's power;
- a step-down that, in the same change, leaves another teacher (a hand-over);
- a module write, as room delete makes each member leave a deleted room
  (``joined_via.module_write``);
- a deactivated account, which Synapse parts from its rooms after the delete
  that was allowed. Read before the lock: that delete may still hold it.

The check holds the lock account delete holds. The lock ends before the
allowed change is stored, so two co-teachers acting in the same instant can
both get through; accepted to keep this simple (owner, #466).
"""

from __future__ import annotations

from typing import Any, Callable, Mapping, Optional, Tuple

from synapse.api.errors import SynapseError

from synapse_pangea_chat.delete_user.only_teacher import (
    DELETE_LOCK_KEY,
    DELETE_LOCK_NAME,
    ONLY_TEACHER_ERRCODE,
    ONLY_TEACHER_REASON,
    deactivated,
    sole_teacher,
)
from synapse_pangea_chat.joined_via import is_module_write
from synapse_pangea_chat.moderation.courses import (
    COURSE_ADMIN_POWER_LEVEL,
    MEMBER_EVENT_TYPE,
    POWER_LEVELS_EVENT_TYPE,
    is_course_admin_in,
    power_level,
)

StateMap = Mapping[Tuple[str, str], Any]
_ALLOW: Tuple[bool, Optional[dict]] = (True, None)


class OnlyTeacherLeave:
    def __init__(self, api: Any) -> None:
        self._api = api
        self._store = api._hs.get_datastores().main
        self._worker_locks = api._hs.get_worker_locks_handler()
        api.register_third_party_rules_callbacks(
            check_event_allowed=self.check_event_allowed
        )

    async def check_event_allowed(
        self, event: Any, state: StateMap
    ) -> Tuple[bool, Optional[dict]]:
        if not self._teacher_giving_up(event, state):
            return _ALLOW
        user_id = event.sender
        if await deactivated(self._store, [user_id]):
            return _ALLOW
        # A step-down counts the teachers the new power levels leave, so one
        # who promotes a co-teacher and steps down in the same change may.
        after = (
            {**state, (POWER_LEVELS_EVENT_TYPE, ""): event}
            if event.type == POWER_LEVELS_EVENT_TYPE
            else None
        )
        # A leave counts only teachers at her level or above: an owner's level
        # stays listed after she leaves, so with only admins left nobody could
        # delete the course or make an owner. A step-down needs no such rule,
        # as below the owner level she no longer holds the highest one.
        counts = (
            None
            if after is not None
            else _at_or_above(state, power_level(state, user_id))
        )
        async with self._worker_locks.acquire_lock(DELETE_LOCK_NAME, DELETE_LOCK_KEY):
            if await sole_teacher(self._api, event.room_id, user_id, after, counts):
                raise SynapseError(
                    409,
                    ONLY_TEACHER_REASON,
                    errcode=ONLY_TEACHER_ERRCODE,
                )
        return _ALLOW

    def _teacher_giving_up(self, event: Any, state: StateMap) -> bool:
        """A local teacher of a course, as the room stood before the event,
        leaving it or lowering her own power below teacher."""
        sender = event.sender
        if (
            not event.is_state()
            or is_module_write()
            or not self._api.is_mine(sender)
            or not is_course_admin_in(state, sender)
        ):
            return False
        if event.type == MEMBER_EVENT_TYPE:
            # content.get, not event.membership: the property raises on a
            # member event without the key.
            return (
                event.state_key == sender and event.content.get("membership") == "leave"
            )
        if event.type == POWER_LEVELS_EVENT_TYPE and event.state_key == "":
            after = {**state, (POWER_LEVELS_EVENT_TYPE, ""): event}
            return power_level(after, sender) < COURSE_ADMIN_POWER_LEVEL
        return False


def _at_or_above(state: StateMap, level: int) -> Callable[[str], bool]:
    return lambda user_id: power_level(state, user_id) >= level
