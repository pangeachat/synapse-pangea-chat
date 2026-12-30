from __future__ import annotations

import json
import unittest
from typing import Any, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

from synapse_pangea_chat.activity_session_previews.get_activity_session_previews import (
    _activity_session_ids,
    _child_room_ids,
    _live_session_ids,
    _member_space_ids,
    get_activity_session_previews,
    has_valid_via,
    is_live_session,
)
from synapse_pangea_chat.activity_session_previews.joinable import SessionAdmission

USER = "@learner:my.domain.name"
SPACE_A = "!spaceA:my.domain.name"
SPACE_B = "!spaceB:my.domain.name"
SESSION_1 = "!session1:my.domain.name"
SESSION_2 = "!session2:my.domain.name"
CHAT = "!chat:my.domain.name"


def _room_store(
    rows: Optional[List[Tuple[Any, ...]]] = None,
    membership: Any = ("join", "$event"),
) -> Any:
    store = MagicMock()
    engine_module = MagicMock()
    engine_module.__name__ = "sqlite3"
    store.db_pool.engine.module = engine_module
    store.db_pool.execute = AsyncMock(return_value=rows or [])
    store.get_local_current_membership_for_user_in_room = AsyncMock(
        return_value=membership
    )
    return store


def _child_row(space_id: str, child_id: str, content: Any) -> Tuple[str, str, str]:
    return (space_id, child_id, json.dumps({"content": content}))


def _plan_row(room_id: str, content: Any) -> Tuple[str, str]:
    return (room_id, json.dumps({"content": content}))


class TestHasValidVia(unittest.TestCase):
    def test_valid_via_list(self) -> None:
        self.assertTrue(has_valid_via({"via": ["my.domain.name"]}))

    def test_removed_child_empty_content(self) -> None:
        self.assertFalse(has_valid_via({}))

    def test_non_dict_content(self) -> None:
        self.assertFalse(has_valid_via(None))

    def test_empty_via(self) -> None:
        self.assertFalse(has_valid_via({"via": []}))

    def test_via_not_a_list(self) -> None:
        self.assertFalse(has_valid_via({"via": "my.domain.name"}))

    def test_via_with_non_string_entry(self) -> None:
        self.assertFalse(has_valid_via({"via": ["my.domain.name", 42]}))


class TestChildRoomIds(unittest.IsolatedAsyncioTestCase):
    async def test_keeps_valid_children_drops_removed_and_self(self) -> None:
        store = _room_store(
            rows=[
                _child_row(SPACE_A, SESSION_1, {"via": ["my.domain.name"]}),
                # Removed child: empty content must not resurface.
                _child_row(SPACE_A, SESSION_2, {}),
                # A space listing itself is skipped.
                _child_row(SPACE_A, SPACE_A, {"via": ["my.domain.name"]}),
                _child_row(SPACE_A, CHAT, {"via": ["my.domain.name"]}),
            ]
        )
        result = await _child_room_ids([SPACE_A], store)
        self.assertEqual(result, [SESSION_1, CHAT])

    async def test_deduplicates_children_across_spaces(self) -> None:
        store = _room_store(
            rows=[
                _child_row(SPACE_A, SESSION_1, {"via": ["my.domain.name"]}),
                _child_row(SPACE_B, SESSION_1, {"via": ["my.domain.name"]}),
            ]
        )
        result = await _child_room_ids([SPACE_A, SPACE_B], store)
        self.assertEqual(result, [SESSION_1])

    async def test_no_spaces_no_query(self) -> None:
        store = _room_store()
        self.assertEqual(await _child_room_ids([], store), [])
        store.db_pool.execute.assert_not_awaited()


class TestActivitySessionIds(unittest.IsolatedAsyncioTestCase):
    async def test_unscoped_returns_every_room_with_a_plan(self) -> None:
        store = _room_store(
            rows=[
                _plan_row(SESSION_1, {"activity_id": "act-1"}),
                _plan_row(SESSION_2, {"activity_id": "act-2"}),
            ]
        )
        result = await _activity_session_ids([SESSION_1, SESSION_2, CHAT], None, store)
        self.assertEqual(result, [SESSION_1, SESSION_2])

    async def test_scoped_keeps_only_the_matching_activity(self) -> None:
        store = _room_store(
            rows=[
                _plan_row(SESSION_1, {"activity_id": "act-1"}),
                _plan_row(SESSION_2, {"activity_id": "act-2"}),
            ]
        )
        result = await _activity_session_ids([SESSION_1, SESSION_2], "act-2", store)
        self.assertEqual(result, [SESSION_2])

    async def test_scoped_skips_malformed_plan_content(self) -> None:
        store = _room_store(rows=[(SESSION_1, json.dumps({"content": "oops"}))])
        result = await _activity_session_ids([SESSION_1], "act-1", store)
        self.assertEqual(result, [])

    async def test_no_children_no_query(self) -> None:
        store = _room_store()
        self.assertEqual(await _activity_session_ids([], None, store), [])
        store.db_pool.execute.assert_not_awaited()


class TestMemberSpaceIds(unittest.IsolatedAsyncioTestCase):
    async def test_joined_space_kept(self) -> None:
        store = _room_store(membership=("join", "$event"))
        self.assertEqual(await _member_space_ids([SPACE_A], USER, store), [SPACE_A])

    async def test_non_member_space_dropped_silently(self) -> None:
        store = _room_store(membership=(None, None))
        self.assertEqual(await _member_space_ids([SPACE_A], USER, store), [])

    async def test_left_space_dropped(self) -> None:
        store = _room_store(membership=("leave", "$event"))
        self.assertEqual(await _member_space_ids([SPACE_A], USER, store), [])

    async def test_lookup_error_drops_that_space_only(self) -> None:
        store = _room_store()
        store.get_local_current_membership_for_user_in_room = AsyncMock(
            side_effect=[Exception("boom"), ("join", "$event")]
        )
        result = await _member_space_ids([SPACE_A, SPACE_B], USER, store)
        self.assertEqual(result, [SPACE_B])


class TestGetActivitySessionPreviews(unittest.IsolatedAsyncioTestCase):
    async def test_sessions_flow_into_room_preview(self) -> None:
        store = _room_store()
        store.db_pool.execute = AsyncMock(
            side_effect=[
                # children query
                [_child_row(SPACE_A, SESSION_1, {"via": ["my.domain.name"]})],
                # plan query
                [_plan_row(SESSION_1, {"activity_id": "act-1"})],
                # joinable check: state, then members
                [],
                [],
            ]
        )
        preview: dict[str, Any] = {SESSION_1: {"pangea.activity_plan": {}}}
        with patch(
            "synapse_pangea_chat.activity_session_previews."
            "get_activity_session_previews.get_room_preview",
            new=AsyncMock(return_value=preview),
        ) as mock_preview:
            result = await get_activity_session_previews(
                [SPACE_A], None, USER, MagicMock(), store, MagicMock()
            )
        self.assertEqual(result, {"rooms": preview})
        mock_preview.assert_awaited_once()
        self.assertEqual(mock_preview.await_args_list[0].args[0], [SESSION_1])
        # Only this membership-gated read asks for the pending invites, for its
        # requester.
        self.assertEqual(mock_preview.await_args_list[0].kwargs["invited_for"], USER)

    async def test_no_sessions_skips_room_preview(self) -> None:
        store = _room_store(rows=[])
        with patch(
            "synapse_pangea_chat.activity_session_previews."
            "get_activity_session_previews.get_room_preview",
            new=AsyncMock(),
        ) as mock_preview:
            result = await get_activity_session_previews(
                [SPACE_A], None, USER, MagicMock(), store, MagicMock()
            )
        self.assertEqual(result, {"rooms": {}})
        mock_preview.assert_not_awaited()


BOT = "@bot:my.domain.name"
PEER = "@peer:my.domain.name"


def _roles(*seats: Tuple[str, Optional[str]]) -> dict:
    return {
        "roles": {
            f"role{i}": {"user_id": user, "finished_at": finished}
            for i, (user, finished) in enumerate(seats)
        }
    }


class TestIsLiveSession(unittest.TestCase):
    def test_someone_seated_and_present_is_live(self) -> None:
        self.assertTrue(is_live_session(_roles((USER, None)), {USER}, BOT))

    def test_everyone_left_is_not_live(self) -> None:
        self.assertFalse(is_live_session(_roles((USER, None)), set(), BOT))

    def test_only_the_bot_present_is_not_live(self) -> None:
        roles = _roles((USER, None), (BOT, None))
        self.assertFalse(is_live_session(roles, {BOT}, BOT))

    def test_present_non_role_member_does_not_count(self) -> None:
        self.assertFalse(is_live_session(_roles((USER, None)), {PEER}, BOT))

    def test_all_present_finished_is_not_live(self) -> None:
        roles = _roles((USER, "2026-12-01T00:00:00Z"), (PEER, None))
        # PEER left unfinished, USER finished and stayed: finished.
        self.assertFalse(is_live_session(roles, {USER}, BOT))

    def test_one_finished_another_still_playing_is_live(self) -> None:
        roles = _roles((USER, "2026-12-01T00:00:00Z"), (PEER, None))
        self.assertTrue(is_live_session(roles, {USER, PEER}, BOT))

    def test_camel_case_finished_key(self) -> None:
        roles = {"roles": {"r": {"user_id": USER, "finishedAt": "2026-12-01"}}}
        self.assertFalse(is_live_session(roles, {USER}, BOT))

    def test_unfinished_bot_seat_does_not_keep_it_live(self) -> None:
        roles = _roles((USER, "2026-12-01T00:00:00Z"), (BOT, None))
        self.assertFalse(is_live_session(roles, {USER, BOT}, BOT))

    def test_no_bot_configured_counts_the_bot_as_a_person(self) -> None:
        roles = _roles((USER, None), (BOT, None))
        self.assertTrue(is_live_session(roles, {BOT}, None))

    def test_malformed_content_is_not_live(self) -> None:
        self.assertFalse(is_live_session(None, {USER}, BOT))
        self.assertFalse(is_live_session({"roles": "x"}, {USER}, BOT))
        self.assertFalse(is_live_session({}, {USER}, BOT))


def _roles_row(room_id: str, content: Any, ts: int = 1000) -> Tuple[str, str]:
    return (room_id, json.dumps({"content": content, "origin_server_ts": ts}))


class TestLiveSessionIds(unittest.IsolatedAsyncioTestCase):
    async def test_keeps_live_drops_finished_and_abandoned(self) -> None:
        store = _room_store()
        store.db_pool.execute = AsyncMock(
            side_effect=[
                [
                    _roles_row(SESSION_1, _roles((USER, None))),
                    _roles_row(SESSION_2, _roles((PEER, "2026-12-01"))),
                ],
                [(SESSION_1, USER), (SESSION_2, PEER)],
            ]
        )
        live, changed = await _live_session_ids(
            [SESSION_1, SESSION_2, CHAT], None, BOT, store
        )
        self.assertEqual(live, [SESSION_1])
        self.assertEqual(changed, [SESSION_1, SESSION_2, CHAT])

    async def test_active_since_drops_older_seats(self) -> None:
        store = _room_store()
        store.db_pool.execute = AsyncMock(
            side_effect=[
                [
                    _roles_row(SESSION_1, _roles((USER, None)), ts=500),
                    _roles_row(SESSION_2, _roles((PEER, "2026-12-01")), ts=2000),
                ],
                [(SESSION_1, USER), (SESSION_2, PEER)],
            ]
        )
        live, changed = await _live_session_ids(
            [SESSION_1, SESSION_2], 1000, BOT, store
        )
        self.assertEqual(live, [])
        self.assertEqual(changed, [SESSION_2])

    async def test_no_sessions_no_query(self) -> None:
        store = _room_store()
        self.assertEqual(await _live_session_ids([], None, BOT, store), ([], []))
        store.db_pool.execute.assert_not_awaited()


class TestGetLiveActivitySessionPreviews(unittest.IsolatedAsyncioTestCase):
    def _store(self) -> Any:
        store = _room_store()
        store.db_pool.execute = AsyncMock(
            side_effect=[
                [
                    _child_row(SPACE_A, SESSION_1, {"via": ["my.domain.name"]}),
                    _child_row(SPACE_A, SESSION_2, {"via": ["my.domain.name"]}),
                ],
                [(SESSION_1, None), (SESSION_2, None)],
                [
                    _roles_row(SESSION_1, _roles((USER, None)), ts=2000),
                    _roles_row(SESSION_2, _roles((PEER, None)), ts=500),
                ],
                [(SESSION_1, USER)],
                # joinable check: state, then members
                [],
                [],
            ]
        )
        return store

    async def _call(self, **kwargs: Any) -> Tuple[Any, Any]:
        config = MagicMock()
        config.user_activity_notification_bot_user_id = BOT
        with patch(
            "synapse_pangea_chat.activity_session_previews."
            "get_activity_session_previews.get_room_preview",
            new=AsyncMock(return_value={SESSION_1: {}}),
        ) as mock_preview:
            result = await get_activity_session_previews(
                [SPACE_A], None, USER, MagicMock(), self._store(), config, **kwargs
            )
        return result, mock_preview

    async def test_live_previews_only_live_sessions(self) -> None:
        result, mock_preview = await self._call(live=True)
        self.assertEqual(mock_preview.await_args_list[0].args[0], [SESSION_1])
        self.assertEqual(result, {"rooms": {SESSION_1: {}}})

    async def test_active_since_adds_followed_rooms(self) -> None:
        result, _ = await self._call(live=True, active_since=1000)
        self.assertEqual(result["followed_rooms"], [SESSION_1])

    async def test_unscoped_plan_query_skips_event_json(self) -> None:
        store = _room_store(rows=[(SESSION_1, None)])
        await _activity_session_ids([SESSION_1], None, store)
        query = store.db_pool.execute.await_args_list[0].args[1]
        self.assertNotIn("event_json", query)


class TestUnjoinableSessionsLeftOut(unittest.IsolatedAsyncioTestCase):
    def _store(self) -> Any:
        store = _room_store()
        store.db_pool.execute = AsyncMock(
            side_effect=[
                [
                    _child_row(SPACE_A, SESSION_1, {"via": ["my.domain.name"]}),
                    _child_row(SPACE_A, SESSION_2, {"via": ["my.domain.name"]}),
                ],
                [(SESSION_1, None), (SESSION_2, None)],
            ]
        )
        return store

    async def _previewed(self, admission: Any) -> Any:
        with (
            patch(
                "synapse_pangea_chat.activity_session_previews."
                "get_activity_session_previews.get_room_preview",
                new=AsyncMock(return_value={}),
            ) as mock_preview,
            patch(
                "synapse_pangea_chat.activity_session_previews."
                "get_activity_session_previews.read_session_admission",
                new=admission,
            ),
        ):
            await get_activity_session_previews(
                [SPACE_A], None, USER, MagicMock(), self._store(), MagicMock()
            )
        return mock_preview.await_args_list[0]

    async def test_an_unjoinable_session_is_not_previewed(self) -> None:
        admission = AsyncMock(
            return_value=SessionAdmission(closed={SESSION_2}, hidden={SESSION_2})
        )
        previewed = await self._previewed(admission)
        self.assertEqual(previewed.args[0], [SESSION_1])
        # Each session goes to the check with the courses that list it.
        self.assertEqual(
            admission.await_args_list[0].args[0],
            {SESSION_1: [SPACE_A], SESSION_2: [SPACE_A]},
        )

    async def test_a_kept_closed_session_is_previewed_as_closed(self) -> None:
        admission = AsyncMock(
            return_value=SessionAdmission(closed={SESSION_2}, hidden=set())
        )
        previewed = await self._previewed(admission)
        self.assertEqual(previewed.args[0], [SESSION_1, SESSION_2])
        # The preview marks it from this read, not from a second one.
        self.assertEqual(previewed.kwargs["closed_rooms"], {SESSION_2})

    async def test_a_failed_check_offers_every_session(self) -> None:
        admission = AsyncMock(side_effect=RuntimeError("boom"))
        with self.assertLogs(
            "synapse.module.synapse_pangea_chat.activity_session_previews",
            level="ERROR",
        ):
            previewed = await self._previewed(admission)
        self.assertEqual(previewed.args[0], [SESSION_1, SESSION_2])
        self.assertEqual(previewed.kwargs["closed_rooms"], set())
