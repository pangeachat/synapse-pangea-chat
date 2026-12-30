import json
import logging
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Set, Tuple

from synapse.module_api import ModuleApi
from synapse.storage.databases.main.room import RoomStore

from synapse_pangea_chat.activity_session_previews.joinable import (
    SessionAdmission,
    read_session_admission,
)
from synapse_pangea_chat.room_preview.constants import (
    EVENT_TYPE_M_ROOM_MEMBER,
    MEMBERSHIP_JOIN,
    PANGEA_ACTIVITY_PLAN_STATE_EVENT_TYPE,
    PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE,
)
from synapse_pangea_chat.room_preview.get_room_preview import get_room_preview

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.activity_session_previews"
)

# https://spec.matrix.org/v1.11/client-server-api/#mspacechild
EVENT_TYPE_M_SPACE_CHILD = "m.space.child"


def _placeholders(room_store: RoomStore, count: int) -> str:
    """Build a parameter-placeholder list matching the active database engine
    (sqlite uses ?, postgres uses %s) — same detection as get_room_preview."""
    database_engine = room_store.db_pool.engine.module.__name__
    return ",".join(["?" if "sqlite" in database_engine else "%s"] * count)


def has_valid_via(content: Any) -> bool:
    """A live m.space.child link carries a non-empty list of server names in
    content.via; a removed child's event has empty content (or an invalid via)
    and must not resurface — mirrors synapse's own hierarchy filtering.

    Takes a decoded JSON dict or an event's content, which Synapse >= 1.159
    exposes as a non-dict Mapping."""
    if not isinstance(content, Mapping):
        return False
    via = content.get("via")
    if not via or not isinstance(via, (list, tuple)):
        return False
    return all(isinstance(v, str) for v in via)


async def _member_space_ids(
    space_ids: List[str],
    requester_id: str,
    room_store: RoomStore,
) -> List[str]:
    """The subset of space_ids the requester is currently joined to. Non-member
    spaces are dropped silently so one stale space id never sinks a batch."""
    member_ids: List[str] = []
    for space_id in space_ids:
        try:
            (
                membership,
                _,
            ) = await room_store.get_local_current_membership_for_user_in_room(
                requester_id, space_id
            )
        except Exception as e:
            logger.warning(
                "Membership lookup failed for %s in %s: %s", requester_id, space_id, e
            )
            continue
        if membership == MEMBERSHIP_JOIN:
            member_ids.append(space_id)
    return member_ids


async def _child_room_ids(
    space_ids: List[str],
    room_store: RoomStore,
) -> List[str]:
    """Direct m.space.child room ids across space_ids, excluding removed
    children (no valid via) and the spaces themselves."""
    return list(await _child_spaces(space_ids, room_store))


async def _child_spaces(
    space_ids: List[str],
    room_store: RoomStore,
) -> Dict[str, List[str]]:
    """Each direct m.space.child room id across space_ids, with the spaces
    among them that list it, excluding removed children (no valid via) and the
    spaces themselves."""
    if not space_ids:
        return {}

    query = f"""
        SELECT cse.room_id, cse.state_key, ej.json
        FROM current_state_events cse
        JOIN event_json ej ON cse.event_id = ej.event_id
        WHERE
            cse.room_id IN ({_placeholders(room_store, len(space_ids))})
            AND cse.type = {_placeholders(room_store, 1)}
        ORDER BY cse.room_id, cse.state_key
    """
    rows = await room_store.db_pool.execute(
        "get_activity_session_preview_space_children",
        query,
        *space_ids,
        EVENT_TYPE_M_SPACE_CHILD,
    )

    children: Dict[str, List[str]] = {}
    spaces = set(space_ids)
    for space_id, state_key, json_data in rows:
        if not state_key or state_key in spaces:
            continue
        event_data = json.loads(json_data) if isinstance(json_data, str) else json_data
        content = event_data.get("content") if isinstance(event_data, dict) else None
        if not has_valid_via(content):
            continue
        listing = children.setdefault(state_key, [])
        if space_id not in listing:
            listing.append(space_id)
    return children


async def _activity_session_ids(
    child_room_ids: List[str],
    activity_id: Optional[str],
    room_store: RoomStore,
) -> List[str]:
    """The child rooms that are activity sessions — rooms carrying a
    pangea.activity_plan state event — optionally narrowed to one activity.

    Queries the plan event type directly, independent of the config-driven
    room_preview_state_event_types list, so a config-trimmed deploy can't
    silently break session discovery.
    """
    if not child_room_ids:
        return []

    # Unscoped, only the plan's presence matters: leave its JSON (a legacy
    # room's embeds the whole plan) in the database.
    columns, join = (
        ("cse.room_id, ej.json", "JOIN event_json ej ON cse.event_id = ej.event_id")
        if activity_id is not None
        else ("cse.room_id, NULL", "")
    )
    query = f"""
        SELECT {columns}
        FROM current_state_events cse
        {join}
        WHERE
            cse.room_id IN ({_placeholders(room_store, len(child_room_ids))})
            AND cse.type = {_placeholders(room_store, 1)}
        ORDER BY cse.room_id
    """
    rows = await room_store.db_pool.execute(
        "get_activity_session_preview_plans",
        query,
        *child_room_ids,
        PANGEA_ACTIVITY_PLAN_STATE_EVENT_TYPE,
    )

    session_ids: List[str] = []
    seen: set = set()
    for room_id, json_data in rows:
        if room_id in seen:
            continue
        if activity_id is not None:
            event_data = (
                json.loads(json_data) if isinstance(json_data, str) else json_data
            )
            content = (
                event_data.get("content", {}) if isinstance(event_data, dict) else {}
            )
            if not isinstance(content, dict):
                continue
            if content.get("activity_id") != activity_id:
                continue
        seen.add(room_id)
        session_ids.append(room_id)
    return session_ids


def _role_finished(role: Mapping[str, Any]) -> bool:
    return bool(role.get("finished_at") or role.get("finishedAt"))


def is_live_session(
    roles_content: Any, joined: Set[str], bot_user_id: Optional[str]
) -> bool:
    """A session is live while it is unfinished and someone holding a seat,
    other than the bot, is still in the room — the app's test
    (room_summary_extension.dart ``isFinished``, ``hasPresentNonBotMember``)
    and the teacher dashboard's (admin-dash-api ``_live_seats``). A room
    without seats has nobody present, so it is never live."""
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
    if not any(role["user_id"] in joined for role in people):
        return False
    finished = any(_role_finished(role) for role in people) and all(
        _role_finished(role) or role["user_id"] not in joined for role in people
    )
    return not finished


async def _live_session_ids(
    session_ids: List[str],
    active_since: Optional[int],
    bot_user_id: Optional[str],
    room_store: RoomStore,
) -> Tuple[List[str], List[str]]:
    """``(live, changed)``: the live sessions among session_ids, and every
    session whose seats (``pangea.activity_roles``) last changed at or after
    ``active_since`` (all of them when unset). With ``active_since``, a live
    session must also have changed since then.

    Two reads, neither touching a room's full state: the seats event, and
    who is joined."""
    if not session_ids:
        return [], []

    roles_query = f"""
        SELECT cse.room_id, ej.json
        FROM current_state_events cse
        JOIN event_json ej ON cse.event_id = ej.event_id
        WHERE
            cse.room_id IN ({_placeholders(room_store, len(session_ids))})
            AND cse.type = {_placeholders(room_store, 1)}
            AND cse.state_key = ''
    """
    roles_rows = await room_store.db_pool.execute(
        "get_activity_session_preview_roles",
        roles_query,
        *session_ids,
        PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE,
    )
    members_query = f"""
        SELECT cse.room_id, cse.state_key
        FROM current_state_events cse
        WHERE
            cse.room_id IN ({_placeholders(room_store, len(session_ids))})
            AND cse.type = {_placeholders(room_store, 1)}
            AND cse.membership = {_placeholders(room_store, 1)}
    """
    member_rows = await room_store.db_pool.execute(
        "get_activity_session_preview_joined",
        members_query,
        *session_ids,
        EVENT_TYPE_M_ROOM_MEMBER,
        MEMBERSHIP_JOIN,
    )

    joined: Dict[str, Set[str]] = {}
    for room_id, user_id in member_rows:
        joined.setdefault(room_id, set()).add(user_id)
    roles_by_room: Dict[str, Dict[str, Any]] = {}
    for room_id, json_data in roles_rows:
        event_data = json.loads(json_data) if isinstance(json_data, str) else json_data
        if isinstance(event_data, dict):
            roles_by_room[room_id] = event_data

    live: List[str] = []
    changed: List[str] = []
    for room_id in session_ids:
        event = roles_by_room.get(room_id, {})
        ts = event.get("origin_server_ts")
        recent = active_since is None or (isinstance(ts, int) and ts >= active_since)
        if not recent:
            continue
        changed.append(room_id)
        if is_live_session(
            event.get("content"), joined.get(room_id, set()), bot_user_id
        ):
            live.append(room_id)
    return live, changed


async def _session_admission(
    session_ids: List[str],
    child_spaces: Mapping[str, List[str]],
    requester_id: str,
    bot_user_id: Optional[str],
    api: ModuleApi,
    room_store: RoomStore,
) -> SessionAdmission:
    """Which of session_ids no new member can join, and which of those this
    requester is not offered (``read_session_admission``)."""
    try:
        return await read_session_admission(
            {room_id: child_spaces.get(room_id, []) for room_id in session_ids},
            requester_id,
            bot_user_id,
            api,
            room_store,
        )
    # silent-ok: discovery must not fail because this extra check did; the
    # session is offered as it was before the check existed, and the failure
    # is logged with its traceback for Sentry.
    except Exception:
        logger.exception("Could not tell which sessions are unjoinable")
        return SessionAdmission(set(), set())


async def get_activity_session_previews(
    space_ids: List[str],
    activity_id: Optional[str],
    requester_id: str,
    api: ModuleApi,
    room_store: RoomStore,
    config: "PangeaChatConfig",
    live: bool = False,
    active_since: Optional[int] = None,
) -> Dict[str, Any]:
    """
    The response body: ``rooms``, the preview data for the activity-session
    rooms under the requester's joined course spaces, in the same shape as
    get_room_preview (room_id -> state_event_type -> state_key -> event JSON,
    plus membership_summary and, in rooms the requester is joined to, the
    pending invitees as invited).

    A thin front on the room_preview reader: resolve each space's direct
    children, gate on the requester's space membership, keep the children
    carrying a pangea.activity_plan (optionally one activity's), then hand the
    survivors to get_room_preview — inheriting its projection, caching, and
    invalidation. See activity-session-previews.instructions.md.

    An unfinished session no new member could join is left out for a
    requester who is not in it, invited to it, or an admin of a course
    listing it (``joinable.py``); for anyone else its preview is marked
    ``closed_to_new_members``.

    With ``live``, only live sessions are previewed (``is_live_session``),
    and with ``active_since`` (ms) too, only those whose seats changed since
    then; the body then also lists ``followed_rooms``, every session whose
    seats changed since then, live or not.

    :param space_ids: Course-space room ids the caller asks about.
    :param activity_id: Optional activity id to narrow the sessions to.
    :param requester_id: The authenticated caller; non-member spaces drop.
    :param api: ModuleApi, passed through to get_room_preview.
    :param room_store: Main datastore for the child/plan/membership queries.
    :param config: Module config (preview state event types, rate limits).
    :param live: Preview only live sessions.
    :param active_since: With ``live``, only sessions whose seats changed at
        or after this time (ms).
    """
    member_ids = await _member_space_ids(space_ids, requester_id, room_store)
    child_spaces = await _child_spaces(member_ids, room_store)
    session_ids = await _activity_session_ids(
        list(child_spaces), activity_id, room_store
    )
    bot_user_id = config.user_activity_notification_bot_user_id
    body: Dict[str, Any] = {}
    if live:
        session_ids, changed = await _live_session_ids(
            session_ids, active_since, bot_user_id, room_store
        )
        if active_since is not None:
            # Every session whose seats changed, hidden ones included: the
            # dashboard follows these to hear of a later change.
            body["followed_rooms"] = changed
    admission = await _session_admission(
        session_ids, child_spaces, requester_id, bot_user_id, api, room_store
    )
    session_ids = [
        room_id for room_id in session_ids if room_id not in admission.hidden
    ]
    body["rooms"] = (
        await get_room_preview(
            session_ids,
            api,
            room_store,
            config,
            invited_for=requester_id,
            closed_rooms=admission.closed,
        )
        if session_ids
        else {}
    )
    return body
