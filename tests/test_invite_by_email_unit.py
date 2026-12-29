"""Unit tests for who a course invite email names as the inviters."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, cast

from synapse_pangea_chat.email_invite.invite_by_email import InviteByEmail

ROOM = "!course:test"


def _state(power: Dict[str, int], members: Dict[str, str]) -> List[Any]:
    events: List[Any] = [
        SimpleNamespace(
            type="m.room.power_levels", state_key="", content={"users": power}
        )
    ]
    for user_id, name in members.items():
        events.append(
            SimpleNamespace(
                type="m.room.member",
                state_key=user_id,
                content={"membership": "join", "displayname": name},
            )
        )
    return events


class _Api:
    def __init__(self, events: List[Any]) -> None:
        self._events = events

    async def get_room_state(self, room_id: str, event_filter: Any) -> Dict[Any, Any]:
        wanted = {event_type for event_type, _ in event_filter}
        return {(e.type, e.state_key): e for e in self._events if e.type in wanted}


def _inviter_names(power: Dict[str, int], members: Dict[str, str]):
    resource = InviteByEmail.__new__(InviteByEmail)
    resource._api = cast(Any, _Api(_state(power, members)))
    return resource._get_inviter_names(ROOM)


class TestInviterNames(unittest.IsolatedAsyncioTestCase):
    async def test_owner_and_co_teachers_are_all_named(self):
        # The course owner sits at 150 and co-teachers at 100: all of them teach the course.
        names = await _inviter_names(
            {
                "@owner:test": 150,
                "@coteacher:test": 100,
                "@student:test": 0,
                "@bot:test": 100,
            },
            {
                "@owner:test": "Owner",
                "@coteacher:test": "Co Teacher",
                "@student:test": "Student",
                "@bot:test": "Bot",
            },
        )
        self.assertEqual(sorted(names), ["Co Teacher", "Owner"])

    async def test_moderators_below_admin_are_not_named(self):
        names = await _inviter_names(
            {"@admin:test": 100, "@mod:test": 50},
            {"@admin:test": "Admin", "@mod:test": "Mod"},
        )
        self.assertEqual(names, ["Admin"])

    async def test_no_admin_in_the_room_names_no_one(self):
        names = await _inviter_names({"@mod:test": 50}, {"@mod:test": "Mod"})
        self.assertEqual(names, [])


if __name__ == "__main__":
    unittest.main()
