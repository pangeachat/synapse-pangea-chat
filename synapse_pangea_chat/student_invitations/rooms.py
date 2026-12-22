"""What the routes read about a course space: who is its admin, its name, its
class code."""

from __future__ import annotations

from typing import Any, List, Mapping, Optional, Set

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


class ModuleCourseAdmins:
    """Course admin = joined, in a space, at power level 100 as the room
    enforces it (room-version creators count), as ``course_member_emails``
    decides it. Read fresh on every call."""

    def __init__(self, api: Any) -> None:
        self._api = api
        self._main = api._hs.get_datastores().main

    async def is_course_admin(self, room_id: str, user_id: str) -> bool:
        return await self._joined(room_id, user_id) and await self.has_admin_level(
            room_id, user_id
        )

    async def has_admin_level(self, room_id: str, user_id: str) -> bool:
        """Whether the course's power levels put ``user_id`` at admin, joined
        or not: they keep a member's entry after they leave."""
        return user_id in await self._at_admin_level(room_id, user_id)

    async def course_admins(self, room_id: str) -> List[str]:
        """The course's admins, from those its power levels and create event
        name, so a large course's members are not all read."""
        return [
            user_id
            for user_id in await self._at_admin_level(room_id)
            if await self._joined(room_id, user_id)
        ]

    async def _joined(self, room_id: str, user_id: str) -> bool:
        membership, _ = await self._main.get_local_current_membership_for_user_in_room(
            user_id, room_id
        )
        return membership == MEMBERSHIP_JOIN

    async def _at_admin_level(
        self, room_id: str, user_id: Optional[str] = None
    ) -> List[str]:
        """``user_id``, or everyone the room names, when at admin level."""
        state = await self._api.get_room_state(
            room_id=room_id,
            event_filter=[(EventTypes.Create, ""), (EventTypes.PowerLevels, "")],
        )
        create = state.get((EventTypes.Create, ""))
        if create is None or create.content.get("type") != SPACE_ROOM_TYPE:
            return []
        creators: Set[str] = set()
        if getattr(create.room_version, "msc4289_creator_power_enabled", False):
            additional = create.content.get("additional_creators", [])
            if isinstance(additional, list):
                creators.update(c for c in additional if isinstance(c, str))
            creators.add(create.sender)
        power = state.get((EventTypes.PowerLevels, ""))
        content = power.content if power is not None else None
        users = content.get("users") if content is not None else None
        named = creators | set(users if isinstance(users, Mapping) else ())
        levels = effective_power_levels(
            sorted(named) if user_id is None else [user_id], content, creators
        )
        return [u for u, level in levels.items() if level >= COURSE_ADMIN_POWER_LEVEL]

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
