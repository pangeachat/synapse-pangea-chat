"""The only teacher of a course cannot leave it (#466), as she cannot delete
her account (#464, ``only_teacher``).

A teacher's own leave of a course is refused while no other active teacher
would remain, with the body account delete answers:
``{"errcode": "PANGEA_ONLY_TEACHER", "error": "only_teacher"}``. A
third-party-rules ``check_event_allowed`` callback, so it covers every way a
leave is sent, not one endpoint; Synapse passes the ``SynapseError`` it
raises on to the client.

Not refused:

- a member who is not a teacher of a course, at no extra cost: the event's
  own room state answers that, and no lock is taken;
- a kick or ban: the open question of #466;
- a module write, as room delete makes each member leave a deleted room
  (``joined_via.module_write``);
- a deactivated account, which Synapse parts from its rooms after the delete
  that was allowed. Read before the lock: that delete may still hold it.

The check holds the lock account delete holds, and an allowed leave counts as
gone for every later check until it is stored (``only_teacher.departing``), so
a leave and a delete, or two leaves, of the last two teachers cannot both see
the other still there.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Tuple

from synapse.api.errors import SynapseError

from synapse_pangea_chat.delete_user.only_teacher import (
    DELETE_LOCK_KEY,
    DELETE_LOCK_NAME,
    ONLY_TEACHER_ERRCODE,
    ONLY_TEACHER_REASON,
    deactivated,
    mark_departing,
    sole_teacher,
)
from synapse_pangea_chat.joined_via import is_module_write
from synapse_pangea_chat.moderation.courses import is_course_admin_in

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
        self, event: Any, state: Mapping[Tuple[str, str], Any]
    ) -> Tuple[bool, Optional[dict]]:
        if not self._teacher_leaving(event, state):
            return _ALLOW
        user_id = event.sender
        if await deactivated(self._store, [user_id]):
            return _ALLOW
        async with self._worker_locks.acquire_lock(DELETE_LOCK_NAME, DELETE_LOCK_KEY):
            if await sole_teacher(self._api, event.room_id, user_id):
                raise SynapseError(
                    409, ONLY_TEACHER_REASON, errcode=ONLY_TEACHER_ERRCODE
                )
            await mark_departing(self._store, event.room_id, user_id, event.event_id)
        return _ALLOW

    def _teacher_leaving(
        self, event: Any, state: Mapping[Tuple[str, str], Any]
    ) -> bool:
        """A local member's own leave of a course she is joined to at
        teacher power, as the room stood before the leave."""
        return (
            event.type == "m.room.member"
            and event.is_state()
            # content.get, not event.membership: the property raises on a
            # member event without the key.
            and event.content.get("membership") == "leave"
            and event.sender == event.state_key
            and not is_module_write()
            and self._api.is_mine(event.sender)
            and is_course_admin_in(state, event.sender)
        )
