import json
import logging
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from synapse.api.constants import EventTypes
from synapse.module_api import ModuleApi
from synapse.storage.databases.main.room import RoomStore

from synapse_pangea_chat.room_preview.constants import (
    COURSE_ADMIN_POWER_LEVEL,
    EVENT_TYPE_M_ROOM_JOIN_RULES,
    EVENT_TYPE_M_ROOM_MEMBER,
    JOIN_RULE_CONTENT_KEY,
    MEMBERSHIP_CONTENT_KEY,
    MEMBERSHIP_INVITE,
    MEMBERSHIP_JOIN,
    PANGEA_ACTIVITY_PLAN_STATE_EVENT_TYPE,
    PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE,
    PANGEA_COURSE_MANAGEMENT_STATE_EVENT_TYPE,
    PANGEA_COURSE_MISSIONS_STATE_EVENT_TYPE,
    PANGEA_COURSE_PLAN_STATE_EVENT_TYPE,
    PANGEA_TEACHER_MODE_STATE_EVENT_TYPE,
)
from synapse_pangea_chat.room_preview.course_list import (
    course_missions_preview,
    teacher_mode_preview,
)

# Reference keys safe to expose for pangea.activity_plan in the unauthenticated
# room preview. Under activities-v2 the event carries only a reference, but
# legacy rooms still embed the full plan body (title, description, goals, vocab,
# media) in this state event; only the reference is exposed publicly.
# play_level is the session's play choice (easy, medium or hard), written once at
# session creation, so the open-session list can show it and match on it.
# goal_xp (what one goal pays in the session) and can_do_id (the Can-Do it counts
# toward) are written with it; the dashboard reads them here (.github#1091).
ACTIVITY_PLAN_PREVIEW_KEYS = (
    "activity_id",
    "version_id",
    "source_course_id",
    "play_level",
    "goal_xp",
    "can_do_id",
)

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.room_preview.get_room_preview"
)

# In-memory cache for room preview data
# Structure: {room_id: (data, timestamp)}
_room_cache: Dict[str, Tuple[Dict[str, Dict[str, Any]], float]] = {}
_CACHE_TTL_SECONDS = 300  # 5 minutes TTL (increased due to reactive invalidation)


def _is_cache_valid(timestamp: float) -> bool:
    """Check if a cache entry is still valid based on TTL."""
    return time.time() - timestamp < _CACHE_TTL_SECONDS


def _get_cached_room(room_id: str) -> Optional[Dict[str, Dict[str, Any]]]:
    """Get cached room data if it exists and is still valid."""
    if room_id in _room_cache:
        data, timestamp = _room_cache[room_id]
        if _is_cache_valid(timestamp):
            return data
        else:
            # Remove expired entry
            del _room_cache[room_id]
    return None


def _cache_room_data(room_id: str, data: Dict[str, Dict[str, Any]]) -> None:
    """Cache room data with current timestamp."""
    _room_cache[room_id] = (data, time.time())


def _cleanup_expired_cache() -> None:
    """Remove expired entries from cache."""
    current_time = time.time()
    expired_keys = [
        room_id
        for room_id, (_, timestamp) in _room_cache.items()
        if current_time - timestamp >= _CACHE_TTL_SECONDS
    ]
    for room_id in expired_keys:
        del _room_cache[room_id]


def invalidate_room_cache(room_id: str) -> None:
    """
    Invalidate cached data for a specific room.

    This function is called reactively when state events change in a room.

    :param room_id: The room ID to invalidate from cache
    """
    _room_cache.pop(room_id, None)


def _filter_join_rules_content(event_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Filter m.room.join_rules event content to only include the 'join_rule' key.

    This ensures we don't expose sensitive or unnecessary information from the
    join_rules state event. Only the 'join_rule' key is included in the content.

    :param event_data: The full Matrix event data containing 'content' field
    :return: A copy of event_data with filtered content
    """
    if not isinstance(event_data, dict):
        return event_data

    content = event_data.get("content", {})
    if not isinstance(content, dict):
        return event_data

    # Only keep the join_rule key in content
    filtered_content = {}
    if JOIN_RULE_CONTENT_KEY in content:
        filtered_content[JOIN_RULE_CONTENT_KEY] = content[JOIN_RULE_CONTENT_KEY]

    # Create a copy of the event data with filtered content
    filtered_event = event_data.copy()
    filtered_event["content"] = filtered_content

    return filtered_event


def _filter_activity_plan_content(event_data: Dict[str, Any]) -> Dict[str, Any]:
    """Project pangea.activity_plan content to the safe reference keys for the
    unauthenticated preview (mirrors _filter_join_rules_content).

    Legacy activity rooms embed the full plan body in this state event; only the
    reference (activity_id, version_id, source_course_id) and the session's
    play_level, goal_xp and can_do_id are ever exposed in the public preview,
    never the activity body, goals, or media.
    """
    if not isinstance(event_data, dict):
        return event_data

    content = event_data.get("content", {})
    if not isinstance(content, dict):
        return event_data

    filtered_content = {
        key: content[key] for key in ACTIVITY_PLAN_PREVIEW_KEYS if key in content
    }
    filtered_event = event_data.copy()
    filtered_event["content"] = filtered_content

    return filtered_event


def _course_missions_event(room_id: str, event_data: Dict[str, Any]) -> Dict[str, Any]:
    """The course's Can-Do list, projected for the preview (course_list.py).
    Empty content stays empty: it is how a list is cleared, and the app reads
    it as no list. A list the app would refuse is previewed as no list."""
    content = event_data.get("content")
    if not content:
        return {**event_data, "content": {}}
    preview = course_missions_preview(content) if isinstance(content, dict) else None
    if preview is None:
        logger.warning(
            "Can-Do list in %s is malformed; previewed as no list, as the app reads it",
            room_id,
        )
        return {**event_data, "content": {}}
    return {**event_data, "content": preview}


def _teacher_mode_event(event_data: Dict[str, Any]) -> Dict[str, Any]:
    """The course's teacher settings, projected to the activity pins."""
    content = event_data.get("content")
    pins = teacher_mode_preview(content if isinstance(content, dict) else {})
    return {**event_data, "content": pins}


async def _keep_lists_from_course_admins(
    room_id: str, room_data: Dict[str, Dict[str, Any]], api: ModuleApi
) -> None:
    """Empty each previewed Can-Do list whose sender is not a course admin now
    (power level 100; a creator counts in rooms that give creators power). The
    app ignores such a list for members, so the preview does too. The cached
    answer is dropped when the room's power levels change (PangeaChat
    ``_on_new_event_room_preview``)."""
    # Imported here: room_code's package imports the modules that load this one.
    from synapse_pangea_chat.room_code.instructor_access import user_power

    lists = room_data.get(PANGEA_COURSE_MISSIONS_STATE_EVENT_TYPE, {})
    if not any(event.get("content") for event in lists.values()):
        return
    state = await api.get_room_state(
        room_id, [(EventTypes.Create, ""), (EventTypes.PowerLevels, "")]
    )
    for state_key, event in lists.items():
        if not event.get("content"):
            continue
        if user_power(state, event.get("sender")) >= COURSE_ADMIN_POWER_LEVEL:
            continue
        logger.info(
            "Can-Do list in %s was not sent by a course admin; previewed as no list",
            room_id,
        )
        lists[state_key] = {**event, "content": {}}


async def _get_membership_summary(
    room_id: str, api: ModuleApi, room_store: RoomStore
) -> Dict[str, str]:
    """
    Get a summary of user memberships in the room.

    :param room_id: The room ID to get membership summary for
    :param api: The ModuleApi instance to query room state
    :param room_store: The RoomStore instance (kept for compatibility, not used)
    :return: Dictionary mapping user_id to membership status (e.g., "join", "leave")
    """
    membership_summary: Dict[str, str] = {}

    try:
        # Get all membership events for the room
        membership_events = await api.get_room_state(room_id)

        # Build membership summary
        for (event_type, state_key), event in membership_events.items():
            if event_type == EVENT_TYPE_M_ROOM_MEMBER:
                if hasattr(event, "content") and event.content:
                    membership = event.content.get(MEMBERSHIP_CONTENT_KEY)
                    if membership:
                        membership_summary[state_key] = membership
                elif isinstance(event, dict):
                    # Handle case where event is a dict
                    content = event.get("content", {})
                    membership = content.get(MEMBERSHIP_CONTENT_KEY)
                    if membership:
                        membership_summary[state_key] = membership

    except Exception as e:
        # Log the error but still return empty dict to ensure robustness
        logger.error(
            "Failed to get membership summary for room %s: %s",
            room_id,
            e,
            exc_info=True,
        )

    return membership_summary


def _add_membership_summary(
    room_data: Dict[str, Dict[str, Any]], membership_summary: Dict[str, str]
) -> None:
    """
    Add membership summary to room data for activity rooms or course rooms.

    For activity rooms (rooms with pangea.activity_roles):
    - The membership summary only includes users who are referenced in the activity
      roles state event. This allows clients to determine who has left the room
      while still seeing all roles (including those of users who have left).

    For course rooms (rooms with pangea.course_plan but no activity_roles):
    - The membership summary includes all users in the room. This allows clients
      to see the current membership state of the course room.

    :param room_data: The room data dictionary to modify in-place
    :param membership_summary: Dictionary mapping user_id to membership status
    """
    has_activity_roles = PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE in room_data
    has_course_plan = PANGEA_COURSE_PLAN_STATE_EVENT_TYPE in room_data

    # Only add membership_summary for activity rooms or course rooms
    if not has_activity_roles and not has_course_plan:
        return

    if has_activity_roles:
        # For activity rooms, filter to only users in activity roles
        activity_roles = room_data[PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE]

        # Collect all user IDs from the activity roles
        user_ids_in_roles: set[str] = set()
        for event_data in activity_roles.values():
            if not isinstance(event_data, dict):
                continue

            content = event_data.get("content", {})
            if not isinstance(content, dict):
                continue

            roles = content.get("roles", {})
            if not isinstance(roles, dict):
                continue

            for role_data in roles.values():
                if isinstance(role_data, dict):
                    user_id = role_data.get("user_id")
                    if user_id:
                        user_ids_in_roles.add(user_id)

        # Create filtered membership summary with only users in activity roles
        filtered_summary = {
            user_id: membership
            for user_id, membership in membership_summary.items()
            if user_id in user_ids_in_roles
        }

        # Add the membership summary to room_data at the top level
        room_data["membership_summary"] = filtered_summary
    else:
        # For course rooms (without activity roles), include all memberships
        room_data["membership_summary"] = membership_summary


def _with_invited(
    room_data: Dict[str, Dict[str, Any]],
    membership_summary: Dict[str, str],
    requester_id: Optional[str],
) -> Dict[str, Any]:
    """
    The room's preview plus ``invited``: who holds a pending invite to this
    room, sorted, shown only to a requester joined to the room itself (anyone
    can link a known room into a space of their own). Built from the
    membership already read for ``membership_summary`` (no extra query) on a
    shallow copy, so the shared cache never carries it and the plain room
    preview never shows it.
    """
    if requester_id is None or membership_summary.get(requester_id) != MEMBERSHIP_JOIN:
        return room_data
    invited = sorted(
        user_id
        for user_id, membership in membership_summary.items()
        if membership == MEMBERSHIP_INVITE
    )
    return {**room_data, "invited": invited}


async def get_room_preview(
    rooms: List[str],
    api: ModuleApi,
    room_store: RoomStore,
    config: "PangeaChatConfig",
    invited_for: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Get room preview data including state events for the specified rooms.

    Uses an in-memory cache with 5-minute TTL for individual room data to improve
    performance on repeated requests. The cache is reactively invalidated when
    relevant state events change.

    Returns a dictionary with the structure:
    {
        [room_id]: {
            [state_event_type]: {
                [state_key]: JSON
            },
            "membership_summary": {
                [user_id]: [membership_status]
            }
        }
    }

    Note: Empty matrix state key will be represented as "default" in the response.
    Note: The membership_summary only includes users who are referenced in the
          activity roles state event, allowing clients to determine who has left
          the room while still seeing all roles.

    :param rooms: List of room IDs to get preview data for.
    :param room_store: The RoomStore instance to query the database.
    :param config: The configuration containing state event types to query.
    :param invited_for: The requester to add each room's pending invitees for,
        as ``invited``, where she is joined to it (see ``_with_invited``); only
        the membership-gated session previews pass it.
    :return: A dictionary mapping room_id to state event data organized by
             event type and state key, plus a membership_summary for activity roles.
    """
    if not rooms or not config.room_preview_state_event_types:
        return {}

    # Clean up expired cache entries periodically
    _cleanup_expired_cache()

    # Check cache for each room and separate cached vs uncached rooms
    result: Dict[str, Dict[str, Any]] = {}
    rooms_to_fetch: List[str] = []

    for room_id in rooms:
        cached_data = _get_cached_room(room_id)
        if cached_data is not None:
            # Get current membership summary and add to cached data
            # in case membership has changed since caching
            membership_summary = await _get_membership_summary(room_id, api, room_store)
            _add_membership_summary(cached_data, membership_summary)
            result[room_id] = _with_invited(
                cached_data, membership_summary, invited_for
            )
        else:
            rooms_to_fetch.append(room_id)

    # If all rooms were cached, return early
    if not rooms_to_fetch:
        return result

    # Fetch uncached rooms from database
    # Check which database backend we are using
    database_engine = room_store.db_pool.engine.module.__name__

    # Create placeholders for room IDs and event types
    room_placeholders = ",".join(
        ["?" if "sqlite" in database_engine else "%s"] * len(rooms_to_fetch)
    )
    event_type_placeholders = ",".join(
        ["?" if "sqlite" in database_engine else "%s"]
        * len(config.room_preview_state_event_types)
    )

    query = f"""
        SELECT cse.room_id, cse.type, cse.state_key, ej.json
        FROM current_state_events cse
        JOIN event_json ej ON cse.event_id = ej.event_id
        WHERE
            cse.room_id IN ({room_placeholders})
            AND cse.type IN ({event_type_placeholders})
        ORDER BY cse.room_id, cse.type, cse.state_key
    """
    params = tuple(rooms_to_fetch + config.room_preview_state_event_types)

    rows = await room_store.db_pool.execute(
        "get_room_preview_state_events",
        query,
        *params,
    )

    # Initialize empty data for all rooms we're fetching
    fetched_room_data: Dict[str, Dict[str, Dict[str, Any]]] = {
        room_id: {} for room_id in rooms_to_fetch
    }

    # Process database results
    for row in rows:
        room_id, event_type, state_key, json_data = row
        if room_id not in fetched_room_data:
            fetched_room_data[room_id] = {}

        # Parse the JSON data if it's a string
        if isinstance(json_data, str):
            event_data = json.loads(json_data)
        else:
            event_data = json_data

        # Return the full Matrix event data (which contains "content" field)
        # Matrix events have a structure like: {"content": {...}, "type": "...", "state_key": "...", ...}
        # We return the complete event data

        # Store the event data, using state_key as a sub-key if present
        if event_type not in fetched_room_data[room_id]:
            fetched_room_data[room_id][event_type] = {}

        # Convert None or empty string state keys to "default"
        key = state_key if state_key is not None and state_key != "" else "default"

        # Filter m.room.join_rules content to only include join_rule key
        if event_type == EVENT_TYPE_M_ROOM_JOIN_RULES:
            event_data = _filter_join_rules_content(event_data)
        # Project pangea.activity_plan to its safe reference keys so a legacy
        # room's embedded plan body never reaches the unauthenticated preview.
        elif event_type == PANGEA_ACTIVITY_PLAN_STATE_EVENT_TYPE:
            event_data = _filter_activity_plan_content(event_data)
        # Only the Protected flag: the controls are the course admin's.
        elif event_type == PANGEA_COURSE_MANAGEMENT_STATE_EVENT_TYPE:
            content = event_data.get("content")
            protected = isinstance(content, dict) and content.get("protected") is True
            event_data = {**event_data, "content": {"protected": protected}}
        # The course's own Can-Do list and its pins, without its schedule.
        elif event_type == PANGEA_COURSE_MISSIONS_STATE_EVENT_TYPE:
            event_data = _course_missions_event(room_id, event_data)
        elif event_type == PANGEA_TEACHER_MODE_STATE_EVENT_TYPE:
            event_data = _teacher_mode_event(event_data)

        fetched_room_data[room_id][event_type][key] = event_data

    # Cache each room's data individually and add to result
    for room_id, room_data in fetched_room_data.items():
        await _keep_lists_from_course_admins(room_id, room_data, api)

        # Get current membership summary and add to room data
        membership_summary = await _get_membership_summary(room_id, api, room_store)

        # Add membership summary for users in activity roles
        _add_membership_summary(room_data, membership_summary)

        _cache_room_data(room_id, room_data)
        result[room_id] = _with_invited(room_data, membership_summary, invited_for)

    return result
