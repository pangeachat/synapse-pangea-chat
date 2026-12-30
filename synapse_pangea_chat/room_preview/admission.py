"""Which rooms no new member can join.

A room that admits a course's members through a ``restricted`` or
``knock_restricted`` join rule lets a join through only when a local member
already in the room may invite. When the last such member leaves, every new
join fails with 404 "No known servers" while the room still reads as open
(#125). A preview says so with ``closed_to_new_members``, and the session list
leaves such a session out for a caller who could only be a new joiner
(``activity_session_previews/joinable.py``). A finished session is never
closed in this sense: nobody is asked to join it.

The check belongs here and not in the app: a preview names seat holders only,
so a teacher or bot in the room with invite power is invisible to a client.
"""

import json
import logging
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Set, Tuple

from synapse.api.constants import EventTypes, JoinRules
from synapse.api.room_versions import KNOWN_ROOM_VERSIONS
from synapse.module_api import ModuleApi
from synapse.storage.databases.main.room import RoomStore

from synapse_pangea_chat.room_preview.constants import (
    MEMBERSHIP_INVITE,
    MEMBERSHIP_JOIN,
    PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE,
)

logger = logging.getLogger("synapse.module.synapse_pangea_chat.room_preview.admission")

#: The key a room's preview carries, set to true, when no new member can join.
CLOSED_TO_NEW_MEMBERS_KEY = "closed_to_new_members"

#: The join rules under which a join needs a member who may invite.
_RESTRICTED_RULES = frozenset({JoinRules.RESTRICTED, JoinRules.KNOCK_RESTRICTED})


#: The state events, each at the empty state key, the check reads.
ADMISSION_EVENT_TYPES = (
    EventTypes.JoinRules,
    EventTypes.PowerLevels,
    EventTypes.Create,
    PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE,
)


class RoomAdmission(NamedTuple):
    """``closed``: the rooms no new member can join. ``members``: each asked
    room's joined and invited members, by room then user."""

    closed: Set[str]
    members: Dict[str, Dict[str, str]]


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


async def _admission_state(
    room_ids: List[str], room_store: RoomStore
) -> Tuple[Dict[str, Dict[str, Mapping[str, Any]]], Dict[str, Dict[str, str]]]:
    """``(state, members)``: each room's join rule, power levels, create
    and seats events by type, and its joined and invited members."""
    state_rows = await room_store.db_pool.execute(
        "get_room_preview_admission_state",
        f"""
        SELECT cse.room_id, cse.type, ej.json
        FROM current_state_events cse
        JOIN event_json ej ON cse.event_id = ej.event_id
        WHERE
            cse.room_id IN ({_placeholders(room_store, len(room_ids))})
            AND cse.type IN ({_placeholders(room_store, len(ADMISSION_EVENT_TYPES))})
            AND cse.state_key = ''
        """,
        *room_ids,
        *ADMISSION_EVENT_TYPES,
    )
    member_rows = await room_store.db_pool.execute(
        "get_room_preview_admission_members",
        f"""
        SELECT cse.room_id, cse.state_key, cse.membership
        FROM current_state_events cse
        WHERE
            cse.room_id IN ({_placeholders(room_store, len(room_ids))})
            AND cse.type = {_placeholders(room_store, 1)}
            AND cse.membership IN ({_placeholders(room_store, 2)})
        """,
        *room_ids,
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


def is_closed_to_new_members(
    events: Mapping[str, Mapping[str, Any]],
    members: Mapping[str, str],
    bot_user_id: Optional[str],
    api: ModuleApi,
) -> bool:
    """Whether no new member can join a room: restricted, unfinished, with no
    local member in it who may invite. ``events`` are its join rule, power
    levels, create and seats events by type (``ADMISSION_EVENT_TYPES``);
    ``members`` its members' memberships by user."""
    rule = _content(events.get(EventTypes.JoinRules)).get("join_rule")
    if rule not in _RESTRICTED_RULES:
        return False
    joined = {
        user_id
        for user_id, membership in members.items()
        if membership == MEMBERSHIP_JOIN
    }
    if someone_can_admit(
        joined,
        events.get(EventTypes.PowerLevels),
        events.get(EventTypes.Create),
        api,
    ):
        return False
    roles = _content(events.get(PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE))
    return not is_finished_session(roles, joined, bot_user_id)


async def read_room_admission(
    room_ids: List[str],
    bot_user_id: Optional[str],
    api: ModuleApi,
    room_store: RoomStore,
) -> RoomAdmission:
    """Which of ``room_ids`` no new member can join. Two reads for the
    batch."""
    if not room_ids:
        return RoomAdmission(set(), {})
    state, members = await _admission_state(room_ids, room_store)
    closed = {
        room_id
        for room_id in room_ids
        if is_closed_to_new_members(
            state.get(room_id, {}), members.get(room_id, {}), bot_user_id, api
        )
    }
    return RoomAdmission(closed, members)
