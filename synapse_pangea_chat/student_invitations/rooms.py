"""What the routes read about a course space: who is its admin, its name, its
class code."""

from __future__ import annotations

from typing import AbstractSet, Any, Mapping, Optional, Set, Tuple

from synapse.api.constants import EventTypes

from synapse_pangea_chat.course_member_emails.members import (
    COURSE_ADMIN_POWER_LEVEL,
    effective_power_levels,
)
from synapse_pangea_chat.room_code.constants import ACCESS_CODE_JOIN_RULE_CONTENT_KEY
from synapse_pangea_chat.student_invitations.protected import (
    COURSE_MANAGEMENT,
    is_protected,
)

SPACE_ROOM_TYPE = "m.space"
MEMBERSHIP_JOIN = "join"


def named_admins(content: Any, creators: AbstractSet[str] = frozenset()) -> Set[str]:
    """Whom a course's power levels name at admin, and its creators. A default
    level of admin names nobody: it is every student's too."""
    users = content.get("users") if content is not None else None
    if not isinstance(users, Mapping):
        users = {}
    levels = effective_power_levels(
        {*users, *creators}, {"users": users}, set(creators)
    )
    return {user for user, level in levels.items() if level >= COURSE_ADMIN_POWER_LEVEL}


class ModuleCourseAdmins:
    """Course admin = joined, in a space, at power level 100 as the room
    enforces it (room-version creators count), as ``course_member_emails``
    decides it. Read fresh on every call."""

    def __init__(self, api: Any) -> None:
        self._api = api
        self._main = api._hs.get_datastores().main

    async def is_course_admin(self, room_id: str, user_id: str) -> bool:
        membership, _ = await self._main.get_local_current_membership_for_user_in_room(
            user_id, room_id
        )
        if membership != MEMBERSHIP_JOIN:
            return False
        power = await self._power(room_id)
        if power is None:
            return False
        levels = effective_power_levels([user_id], *power)
        return levels[user_id] >= COURSE_ADMIN_POWER_LEVEL

    async def named(self, room_id: str) -> Set[str]:
        """The course's ``named_admins``, joined or not: the power levels keep
        a member's entry after they leave."""
        power = await self._power(room_id)
        return named_admins(*power) if power is not None else set()

    async def _power(self, room_id: str) -> Optional[Tuple[Any, Set[str]]]:
        """The course's power levels, and the creators its room version puts
        above them; None for a room that is no course."""
        state = await self._api.get_room_state(
            room_id=room_id,
            event_filter=[(EventTypes.Create, ""), (EventTypes.PowerLevels, "")],
        )
        create = state.get((EventTypes.Create, ""))
        if create is None or create.content.get("type") != SPACE_ROOM_TYPE:
            return None
        creators: Set[str] = set()
        if getattr(create.room_version, "msc4289_creator_power_enabled", False):
            additional = create.content.get("additional_creators", [])
            if isinstance(additional, list):
                creators.update(c for c in additional if isinstance(c, str))
            creators.add(create.sender)
        power = state.get((EventTypes.PowerLevels, ""))
        return power.content if power is not None else None, creators

    async def is_protected(self, room_id: str) -> bool:
        """Whether the course is Protected (``protected.py``)."""
        state = await self._api.get_room_state(
            room_id=room_id, event_filter=[(COURSE_MANAGEMENT, "")]
        )
        return is_protected(state)


class ModuleCourseRooms:
    def __init__(self, api: Any) -> None:
        self._api = api
        self._main = api._hs.get_datastores().main

    async def _state_content(self, room_id: str, event_type: str) -> Mapping:
        state = await self._api.get_room_state(
            room_id=room_id, event_filter=[(event_type, "")]
        )
        event = state.get((event_type, ""))
        # Event content is an immutable mapping, not a dict.
        content = event.content if event is not None else None
        return content if isinstance(content, Mapping) else {}

    async def course_name(self, room_id: str) -> Optional[str]:
        name = (await self._state_content(room_id, EventTypes.Name)).get("name")
        return name if isinstance(name, str) and name else None

    async def course_topic(self, room_id: str) -> Optional[str]:
        topic = (await self._state_content(room_id, EventTypes.Topic)).get("topic")
        return topic if isinstance(topic, str) and topic else None

    async def access_code(self, room_id: str) -> Optional[str]:
        content = await self._state_content(room_id, EventTypes.JoinRules)
        code = content.get(ACCESS_CODE_JOIN_RULE_CONTENT_KEY)
        return code if isinstance(code, str) and code else None

    async def membership(self, room_id: str, user_id: str) -> Optional[str]:
        membership, _ = await self._main.get_local_current_membership_for_user_in_room(
            user_id, room_id
        )
        return membership
