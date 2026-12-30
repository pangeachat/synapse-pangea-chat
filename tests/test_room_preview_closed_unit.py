"""The preview's ``closed_to_new_members`` mark: a room no new member can
join says so.

Worked out from the state the preview already reads each request, so it costs
no extra query and is never older than the request.
"""

from __future__ import annotations

import json
import unittest
from typing import Any, Dict, Optional, Set
from unittest.mock import AsyncMock, MagicMock

from synapse_pangea_chat.room_preview.get_room_preview import (
    _room_cache,
    get_room_preview,
)

SERVER = "my.domain.name"
ROOM = f"!session:{SERVER}"
HOST = f"@host:{SERVER}"
PEER = f"@peer:{SERVER}"
MARK = "closed_to_new_members"
ROLES = {"roles": {"r1": {"user_id": PEER}}}


def _event(content: Dict[str, Any], sender: str = HOST) -> Any:
    event = MagicMock()
    event.content = content
    event.sender = sender
    return event


def _api(
    memberships: Dict[str, str],
    join_rule: str = "knock_restricted",
    roles: Optional[Dict[str, Any]] = None,
    room_version: str = "11",
    power_users: Optional[Dict[str, int]] = None,
) -> Any:
    """A session room HOST created: inviting takes 50, HOST holds 100."""
    api = MagicMock()
    api.is_mine = lambda user_id: user_id.endswith(f":{SERVER}")
    state = {
        ("m.room.join_rules", ""): _event({"join_rule": join_rule}),
        ("m.room.power_levels", ""): _event(
            {"invite": 50, "users": {HOST: 100} if power_users is None else power_users}
        ),
        ("m.room.create", ""): _event({"room_version": room_version}),
        ("pangea.activity_roles", ""): _event(ROLES if roles is None else roles),
    }
    for user, membership in memberships.items():
        state[("m.room.member", user)] = _event({"membership": membership}, user)
    api.get_room_state = AsyncMock(return_value=state)
    return api


def _store() -> Any:
    store = MagicMock()
    engine_module = MagicMock()
    engine_module.__name__ = "sqlite3"
    store.db_pool.engine.module = engine_module
    store.db_pool.execute = AsyncMock(
        return_value=[
            (ROOM, "pangea.activity_roles", "", json.dumps({"content": ROLES}))
        ]
    )
    return store


def _config() -> Any:
    config = MagicMock()
    config.room_preview_state_event_types = ["pangea.activity_roles"]
    config.user_activity_notification_bot_user_id = f"@bot:{SERVER}"
    return config


class TestClosedToNewMembers(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _room_cache.clear()

    def tearDown(self) -> None:
        _room_cache.clear()

    async def _read(
        self, api: Any, store: Any, closed_rooms: Optional[Set[str]] = None
    ) -> Dict[str, Any]:
        result = await get_room_preview(
            [ROOM], api, store, _config(), closed_rooms=closed_rooms
        )
        return result[ROOM]

    async def test_a_room_whose_host_is_present_is_not_marked(self) -> None:
        room = await self._read(_api({HOST: "join", PEER: "join"}), _store())
        self.assertNotIn(MARK, room)

    async def test_a_room_whose_host_left_is_marked(self) -> None:
        room = await self._read(_api({HOST: "leave", PEER: "join"}), _store())
        self.assertIs(room[MARK], True)

    async def test_a_room_that_is_not_restricted_is_not_marked(self) -> None:
        api = _api({HOST: "leave", PEER: "join"}, join_rule="knock")
        self.assertNotIn(MARK, await self._read(api, _store()))

    async def test_a_finished_session_is_not_marked(self) -> None:
        finished = {"roles": {"r1": {"user_id": PEER, "finished_at": "2026-12-30"}}}
        api = _api({HOST: "leave", PEER: "join"}, roles=finished)
        self.assertNotIn(MARK, await self._read(api, _store()))

    async def test_a_version_12_creator_can_invite_unlisted(self) -> None:
        """From version 12 the creator outranks every level and is not listed
        in the power levels: the create event's sender names them."""
        api = _api({HOST: "join", PEER: "join"}, room_version="12", power_users={})
        self.assertNotIn(MARK, await self._read(api, _store()))
        _room_cache.clear()
        api = _api({HOST: "leave", PEER: "join"}, room_version="12", power_users={})
        self.assertIs((await self._read(api, _store()))[MARK], True)

    async def test_a_pending_invite_does_not_open_the_room(self) -> None:
        """The mark does not depend on who asks: an invitee can still accept,
        and nobody else can join."""
        invitee = f"@invitee:{SERVER}"
        api = _api({HOST: "leave", PEER: "join", invitee: "invite"})
        self.assertIs((await self._read(api, _store()))[MARK], True)

    async def test_the_mark_follows_the_host_without_a_state_query(self) -> None:
        store = _store()
        await self._read(_api({HOST: "join", PEER: "join"}), store)
        # The host left: the cached preview answers, marked from fresh state.
        room = await self._read(_api({HOST: "leave", PEER: "join"}), store)
        self.assertIs(room[MARK], True)
        self.assertEqual(store.db_pool.execute.await_count, 1)
        # And it is never left in the shared cache.
        room = await self._read(_api({HOST: "join", PEER: "join"}), store)
        self.assertNotIn(MARK, room)

    async def test_a_caller_who_already_knows_is_believed(self) -> None:
        """The session list has read which sessions are closed; the preview
        marks those and does not work it out again."""
        open_room = _api({HOST: "join", PEER: "join"})
        self.assertIs((await self._read(open_room, _store(), {ROOM}))[MARK], True)
        _room_cache.clear()
        closed_room = _api({HOST: "leave", PEER: "join"})
        self.assertNotIn(MARK, await self._read(closed_room, _store(), set()))

    async def test_a_failed_check_previews_the_room_unmarked(self) -> None:
        api = _api({HOST: "leave", PEER: "join"})
        api.is_mine = MagicMock(side_effect=RuntimeError("boom"))
        with self.assertLogs(
            "synapse.module.synapse_pangea_chat.room_preview.get_room_preview",
            level="ERROR",
        ):
            room = await self._read(api, _store())
        self.assertNotIn(MARK, room)
        self.assertEqual(room["membership_summary"], {PEER: "join"})
