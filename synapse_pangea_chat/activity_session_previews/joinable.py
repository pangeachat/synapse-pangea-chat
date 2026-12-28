"""Which unfinished sessions a caller is not offered, because no new member
could join them (#125).

A session admits its course's members through a ``restricted`` or
``knock_restricted`` join rule, and Synapse lets such a join through only when
a local member already in the room may invite. When the last such member
leaves, every new join fails with 404 "No known servers" while the room still
reads as open. So the session list leaves such a room out for a caller who
could only be a new joiner: not in it, not invited to it, and not an admin of
a course that lists it. A course admin keeps it because the teacher dashboard
reads this same list and has to show a session with students in it; a
finished session is kept because nobody is asked to join it.

The check belongs here and not in the app: a preview names seat holders only,
so a teacher or bot in the room with invite power is invisible to a client.
"""

import json
import logging
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from synapse.api.constants import EventTypes, JoinRules
from synapse.api.room_versions import KNOWN_ROOM_VERSIONS
from synapse.module_api import ModuleApi
from synapse.storage.databases.main.room import RoomStore

from synapse_pangea_chat.room_preview.constants import (
    MEMBERSHIP_INVITE,
    MEMBERSHIP_JOIN,
    PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE,
)

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.activity_session_previews"
)

#: The join rules under which a join needs a member who may invite.
_RESTRICTED_RULES = frozenset({JoinRules.RESTRICTED, JoinRules.KNOCK_RESTRICTED})
_INSTRUCTOR_POWER = 100


def _placeholders(room_store: RoomStore, count: int) -> str:
    database_engine = room_store.db_pool.engine.module.__name__
    return ",".join(["?" if "sqlite" in database_engine else "%s"] * count)


def _event(json_data: Any) -> Mapping[str, Any]:
    event = json.loads(json_data) if isinstance(json_data, str) else json_data
    return event if isinstance(event, Mapping) else {}


def _content(event: Optional[Mapping[str, Any]]) -> Mapping[str, Any]:
    content = event.get("content") if event else None
    return content if isinstance(content, Mapping) else {}


def _creators(create: Optional[Mapping[str, Any]]) -> Set[str]:
    """The members holding creator power: in a room version that gives its
    creators unbounded power, the create event's sender and its additional
    creators; in any other version, nobody."""
    content = _content(create)
    version = KNOWN_ROOM_VERSIONS.get(str(content.get("room_version", "1")))
    if not getattr(version, "msc4289_creator_power_enabled", False):
        return set()
    creators: Set[Any] = {create.get("sender")} if create else set()
    additional = content.get("additional_creators")
    if isinstance(additional, (list, tuple)):
        creators.update(additional)
    return {user_id for user_id in creators if isinstance(user_id, str)}


def someone_can_admit(
    joined: Set[str],
    power_levels: Optional[Mapping[str, Any]],
    create: Optional[Mapping[str, Any]],
    api: ModuleApi,
) -> bool:
    """Whether a local member in the room may invite, which is what a
    restricted join needs. With no power levels event, or none naming
    ``invite``, Matrix puts the invite level at 0."""
    # Imported here: room_code's package imports this one's.
    from synapse_pangea_chat.room_code.instructor_access import _level

    content = _content(power_levels)
    invite_level = _level(content.get("invite"), 0)
    users_default = _level(content.get("users_default"), 0)
    users = content.get("users")
    levels: Mapping[str, Any] = users if isinstance(users, Mapping) else {}
    creators = _creators(create)
    return any(
        api.is_mine(user_id)
        and (
            user_id in creators
            or _level(levels.get(user_id), users_default) >= invite_level
        )
        for user_id in joined
    )


def is_finished_session(
    roles_content: Any, joined: Set[str], bot_user_id: Optional[str]
) -> bool:
    """The app's test (room_summary_extension.dart ``isFinished``): someone
    other than the bot finished, and everyone else seated finished or left."""
    roles = roles_content.get("roles") if isinstance(roles_content, Mapping) else None
    if not isinstance(roles, Mapping):
        return False
    people = [
        role
        for role in roles.values()
        if isinstance(role, Mapping)
        and isinstance(role.get("user_id"), str)
        and role.get("user_id") != bot_user_id
    ]

    def done(role: Mapping[str, Any]) -> bool:
        return bool(role.get("finished_at") or role.get("finishedAt"))

    return any(done(role) for role in people) and all(
        done(role) or role["user_id"] not in joined for role in people
    )


async def _session_state(
    session_ids: List[str], room_store: RoomStore
) -> Tuple[Dict[str, Dict[str, Mapping[str, Any]]], Dict[str, Dict[str, str]]]:
    """``(state, members)``: each session's join rule, power levels, create
    and seats events by type, and its joined and invited members."""
    types = (
        EventTypes.JoinRules,
        EventTypes.PowerLevels,
        EventTypes.Create,
        PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE,
    )
    state_rows = await room_store.db_pool.execute(
        "get_activity_session_preview_joinable_state",
        f"""
        SELECT cse.room_id, cse.type, ej.json
        FROM current_state_events cse
        JOIN event_json ej ON cse.event_id = ej.event_id
        WHERE
            cse.room_id IN ({_placeholders(room_store, len(session_ids))})
            AND cse.type IN ({_placeholders(room_store, len(types))})
            AND cse.state_key = ''
        """,
        *session_ids,
        *types,
    )
    member_rows = await room_store.db_pool.execute(
        "get_activity_session_preview_joinable_members",
        f"""
        SELECT cse.room_id, cse.state_key, cse.membership
        FROM current_state_events cse
        WHERE
            cse.room_id IN ({_placeholders(room_store, len(session_ids))})
            AND cse.type = {_placeholders(room_store, 1)}
            AND cse.membership IN ({_placeholders(room_store, 2)})
        """,
        *session_ids,
        EventTypes.Member,
        MEMBERSHIP_JOIN,
        MEMBERSHIP_INVITE,
    )
    state: Dict[str, Dict[str, Mapping[str, Any]]] = {}
    for room_id, event_type, json_data in state_rows:
        state.setdefault(room_id, {})[event_type] = _event(json_data)
    members: Dict[str, Dict[str, str]] = {}
    for room_id, user_id, membership in member_rows:
        members.setdefault(room_id, {})[user_id] = membership
    return state, members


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


async def unjoinable_session_ids(
    session_spaces: Mapping[str, List[str]],
    requester_id: str,
    bot_user_id: Optional[str],
    api: ModuleApi,
    room_store: RoomStore,
) -> Set[str]:
    """The sessions among ``session_spaces`` (session id -> the course spaces
    listing it) to leave out for this requester: restricted, unfinished, with
    no local member in them who may invite, where the requester is neither in
    the room, invited to it, nor an admin of a course listing it."""
    session_ids = list(session_spaces)
    if not session_ids:
        return set()
    state, members = await _session_state(session_ids, room_store)

    stuck: List[str] = []
    for room_id in session_ids:
        events = state.get(room_id, {})
        rule = _content(events.get(EventTypes.JoinRules)).get("join_rule")
        if rule not in _RESTRICTED_RULES:
            continue
        room_members = members.get(room_id, {})
        if requester_id in room_members:
            continue
        joined = {
            user_id
            for user_id, membership in room_members.items()
            if membership == MEMBERSHIP_JOIN
        }
        if someone_can_admit(
            joined,
            events.get(EventTypes.PowerLevels),
            events.get(EventTypes.Create),
            api,
        ):
            continue
        roles = _content(events.get(PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE))
        if is_finished_session(roles, joined, bot_user_id):
            continue
        stuck.append(room_id)

    admin_of: Dict[str, bool] = {}
    hidden: Set[str] = set()
    for room_id in stuck:
        for space_id in session_spaces[room_id]:
            if space_id not in admin_of:
                admin_of[space_id] = await _is_course_admin(api, space_id, requester_id)
        if not any(admin_of[space_id] for space_id in session_spaces[room_id]):
            hidden.add(room_id)
    return hidden
