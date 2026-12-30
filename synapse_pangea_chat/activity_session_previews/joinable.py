"""Which unfinished sessions a caller is not offered, because no new member
could join them (#125).

``room_preview/admission.py`` says which rooms no new member can join. The
session list leaves such a session out for a caller who could only be a new
joiner: not in it, not invited to it, and not an admin of a course that lists
it. A course admin keeps it because the teacher dashboard reads this same list
and has to show a session with students in it.
"""

import logging
from typing import Dict, List, Mapping, NamedTuple, Optional, Set

from synapse.api.constants import EventTypes
from synapse.module_api import ModuleApi
from synapse.storage.databases.main.room import RoomStore

from synapse_pangea_chat.room_preview.admission import read_room_admission

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.activity_session_previews"
)

_INSTRUCTOR_POWER = 100


class SessionAdmission(NamedTuple):
    """``closed``: the sessions no new member can join. ``hidden``: those
    among them this requester is not offered."""

    closed: Set[str]
    hidden: Set[str]


async def _is_course_admin(api: ModuleApi, space_id: str, user_id: str) -> bool:
    """Whether a joined member of the course holds instructor power in it. The
    caller's membership of the space is already established."""
    # Imported here: room_code's package imports this one's.
    from synapse_pangea_chat.room_code.instructor_access import user_power

    state = await api.get_room_state(
        space_id,
        event_filter=[(EventTypes.Create, ""), (EventTypes.PowerLevels, "")],
    )
    return user_power(state, user_id) >= _INSTRUCTOR_POWER


async def read_session_admission(
    session_spaces: Mapping[str, List[str]],
    requester_id: str,
    bot_user_id: Optional[str],
    api: ModuleApi,
    room_store: RoomStore,
) -> SessionAdmission:
    """For the sessions in ``session_spaces`` (session id -> the course spaces
    listing it): which no new member can join, and which of those to leave out
    for this requester, who is neither in the room, invited to it, nor an
    admin of a course listing it."""
    closed, members = await read_room_admission(
        list(session_spaces), bot_user_id, api, room_store
    )

    admin_of: Dict[str, bool] = {}
    hidden: Set[str] = set()
    # Sorted so the course power reads come in a stable order.
    for room_id in sorted(closed):
        if requester_id in members.get(room_id, {}):
            continue
        for space_id in session_spaces[room_id]:
            if space_id not in admin_of:
                admin_of[space_id] = await _is_course_admin(api, space_id, requester_id)
        if not any(admin_of[space_id] for space_id in session_spaces[room_id]):
            hidden.add(room_id)
    return SessionAdmission(closed, hidden)
