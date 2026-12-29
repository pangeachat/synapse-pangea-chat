"""Current instructor authority, including creator power in newer rooms."""

import logging
from typing import FrozenSet

from synapse.api.constants import EventTypes

from synapse_pangea_chat.bot_user_ids import is_probable_bot_user_id

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.room_code.instructor_access"
)


def user_power(state, user_id):
    create = state.get((EventTypes.Create, ""))
    if create is not None and getattr(
        create.room_version, "msc4289_creator_power_enabled", False
    ):
        if user_id == create.sender or user_id in create.content.get(
            "additional_creators", []
        ):
            return float("inf")
    power = state.get((EventTypes.PowerLevels, ""))
    if power is None:
        return 0
    users_default = _level(power.content.get("users_default"), 0)
    return _level(power.content.get("users", {}).get(user_id), users_default)


def _level(value, default):
    """A power level as an int. Old room versions let a string through, and a
    comparison against it would raise instead of answering."""
    if value is None:
        return default
    if not isinstance(value, bool):
        try:
            return int(value)
        except (TypeError, ValueError):
            pass
    logger.warning("Non-integer power level %r; using %d", value, default)
    return default


def is_joined_instructor(state, user_id):
    member = state.get((EventTypes.Member, user_id))
    return bool(
        member
        and member.content.get("membership") == "join"
        and user_power(state, user_id) >= 100
    )


def joined_local_instructors(api, state):
    """Local, currently joined members with instructor power, strongest first
    (ties by user id): the accounts eligible to act for the room — to invite
    an additional instructor and grant their rights. Never promotes anyone to
    manufacture a sender; an empty answer means explicit recovery."""
    candidates = [
        key
        for kind, key in state
        if kind == EventTypes.Member
        and api.is_mine(key)
        and is_joined_instructor(state, key)
    ]
    return sorted(candidates, key=lambda user: (-user_power(state, user), user))


async def course_admins(api, space_id) -> FrozenSet[str]:
    """A course's admins: its joined, local, non-bot members at instructor
    power. Reads the create event too, so a room-version-12 creator counts."""
    state = await api.get_room_state(
        space_id,
        event_filter=[
            (EventTypes.Create, ""),
            (EventTypes.PowerLevels, ""),
            (EventTypes.Member, None),
        ],
    )
    return course_admins_in(api, state)


def course_admins_in(api, state) -> FrozenSet[str]:
    """``course_admins`` over a given state: the room's, or one a change
    would make."""
    return frozenset(
        user_id
        for user_id in joined_local_instructors(api, state)
        if isinstance(user_id, str) and not is_probable_bot_user_id(user_id)
    )
