from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from synapse_pangea_chat import rate_limit
from synapse_pangea_chat.config import PangeaChatConfig
from synapse_pangea_chat.delete_room.cleanup_space_relationships import (
    cleanup_space_relationships,
)
from synapse_pangea_chat.delete_room.delete_room import DeleteRoom
from synapse_pangea_chat.delete_room.user_has_highest_power_level import (
    user_has_highest_power_level,
)
from synapse_pangea_chat.rate_limit import is_rate_limited

USER = "@teacher:my.domain.name"
OTHER = "@student:my.domain.name"
BOT = "@bot:my.domain.name"
ROOM = "!room:my.domain.name"
SPACE = "!space:my.domain.name"
LOGGER = "synapse.module.synapse_pangea_chat.delete_room"


def _api_with_power_levels(content: dict | None) -> MagicMock:
    api = MagicMock()
    state = {}
    if content is not None:
        state[("m.room.power_levels", "")] = SimpleNamespace(
            type="m.room.power_levels", content=content
        )
    api.get_room_state = AsyncMock(return_value=state)
    return api


class TestUserHasHighestPowerLevel(unittest.IsolatedAsyncioTestCase):
    async def test_no_power_levels_event_denies(self):
        api = _api_with_power_levels(None)
        self.assertFalse(await user_has_highest_power_level(api, USER, ROOM))

    async def test_empty_users_map_everyone_at_default_qualifies(self):
        api = _api_with_power_levels({"users_default": 0, "users": {}})
        self.assertTrue(await user_has_highest_power_level(api, USER, ROOM))

    async def test_tie_at_top_qualifies(self):
        api = _api_with_power_levels({"users": {USER: 100, OTHER: 100}})
        self.assertTrue(await user_has_highest_power_level(api, USER, ROOM))

    async def test_below_top_denies(self):
        api = _api_with_power_levels({"users": {USER: 50, OTHER: 100}})
        self.assertFalse(await user_has_highest_power_level(api, USER, ROOM))

    async def test_unlisted_requester_below_listed_admin_denies(self):
        api = _api_with_power_levels({"users_default": 0, "users": {OTHER: 100}})
        self.assertFalse(await user_has_highest_power_level(api, USER, ROOM))

    async def test_listed_requester_below_users_default_denies(self):
        api = _api_with_power_levels({"users_default": 100, "users": {USER: 50}})
        self.assertFalse(await user_has_highest_power_level(api, USER, ROOM))

    async def test_joined_members_ignore_a_departed_admin(self):
        api = _api_with_power_levels({"users": {OTHER: 100, USER: 50}})
        self.assertTrue(
            await user_has_highest_power_level(api, USER, ROOM, joined_members={USER})
        )

    async def test_joined_members_still_count_a_joined_admin(self):
        api = _api_with_power_levels({"users": {OTHER: 100, USER: 50}})
        self.assertFalse(
            await user_has_highest_power_level(
                api, USER, ROOM, joined_members={USER, OTHER}
            )
        )

    async def test_joined_members_count_an_unlisted_member_at_users_default(self):
        api = _api_with_power_levels({"users_default": 100, "users": {USER: 50}})
        self.assertFalse(
            await user_has_highest_power_level(
                api, USER, ROOM, joined_members={USER, OTHER}
            )
        )


def _event(event_type: str, state_key: str, content: dict) -> SimpleNamespace:
    return SimpleNamespace(type=event_type, state_key=state_key, content=content)


def _joined(user_id: str) -> SimpleNamespace:
    return _event("m.room.member", user_id, {"membership": "join"})


def _api_for_unlink(space_power_levels: dict, space_members: list) -> MagicMock:
    """ROOM is a child of SPACE, whose state is the given levels and members."""
    api = MagicMock()
    api.is_mine = lambda user_id: user_id.endswith(":my.domain.name")
    space_state = [
        _event("m.room.power_levels", "", space_power_levels),
        _event("m.space.child", ROOM, {"via": ["my.domain.name"]}),
        *space_members,
    ]

    async def get_room_state(room_id, event_filter):
        if room_id == ROOM:
            events = [_event("m.space.parent", SPACE, {"via": ["my.domain.name"]})]
        else:
            events = space_state
        types = {event_type for event_type, _ in event_filter}
        return {(e.type, e.state_key): e for e in events if e.type in types}

    api.get_room_state = AsyncMock(side_effect=get_room_state)
    api.create_and_send_event_into_room = AsyncMock()
    return api


class TestCleanupSpaceRelationships(unittest.IsolatedAsyncioTestCase):
    def assert_unlinked_as(self, api: MagicMock, sender: str):
        api.create_and_send_event_into_room.assert_awaited_once()
        event = api.create_and_send_event_into_room.await_args.args[0]
        self.assertEqual(event["room_id"], SPACE)
        self.assertEqual(event["state_key"], ROOM)
        self.assertEqual(event["content"], {})
        self.assertEqual(event["sender"], sender)

    async def test_a_requester_who_may_change_the_space_unlinks_as_themselves(self):
        api = _api_for_unlink(
            {"users": {USER: 50, OTHER: 100}}, [_joined(USER), _joined(OTHER)]
        )
        await cleanup_space_relationships(api, ROOM, USER)
        self.assert_unlinked_as(api, USER)

    async def test_a_requester_outside_the_space_unlinks_as_its_top_member(self):
        # Courses the client creates let every member change their children,
        # so the student could send it too; the teacher outranks them.
        api = _api_for_unlink(
            {"users": {USER: 100}, "events": {"m.space.child": 0}},
            [_joined(OTHER), _joined(USER)],
        )
        await cleanup_space_relationships(api, ROOM, BOT)
        self.assert_unlinked_as(api, USER)

    async def test_departed_and_remote_members_are_not_chosen(self):
        api = _api_for_unlink(
            {
                "users": {
                    "@gone:my.domain.name": 100,
                    "@remote:other.server": 100,
                    OTHER: 50,
                }
            },
            [
                _event(
                    "m.room.member", "@gone:my.domain.name", {"membership": "leave"}
                ),
                _joined("@remote:other.server"),
                _joined(OTHER),
            ],
        )
        await cleanup_space_relationships(api, ROOM, BOT)
        self.assert_unlinked_as(api, OTHER)

    async def test_a_link_no_member_may_remove_is_left_with_a_warning(self):
        # m.space.child falls back to state_default, which defaults to 50
        api = _api_for_unlink({"users": {OTHER: 0}}, [_joined(OTHER)])
        with self.assertLogs(
            "synapse.module.synapse_pangea_chat.delete_room.cleanup_space_relationships",
            level="WARNING",
        ) as logs:
            await cleanup_space_relationships(api, ROOM, BOT)
        api.create_and_send_event_into_room.assert_not_awaited()
        self.assertEqual([r.levelname for r in logs.records], ["WARNING"])


class TestLeavesThatFail(unittest.IsolatedAsyncioTestCase):
    """The bot, whose name sorts between the others', deletes a room."""

    ANNA = "@anna:my.domain.name"
    FAR = "@far:other.server"

    async def delete(self, failures: dict[str, int]) -> list[str]:
        """Delete the room, with each of ``failures`` failing to leave that
        many times. Everyone who left, in order."""
        rate_limit.forget_requests()
        self.tries: list[str] = []
        left: list[str] = []

        async def leave(sender, target, room_id, membership, content):
            self.assertEqual((sender, room_id, membership), (target, ROOM, "leave"))
            self.tries.append(target)
            if self.tries.count(target) <= failures.get(target, 0):
                raise RuntimeError("refused")
            left.append(target)

        api = MagicMock()
        api.is_mine = lambda user_id: user_id.endswith(":my.domain.name")
        api.is_user_admin = AsyncMock(return_value=True)
        api.update_room_membership = AsyncMock(side_effect=leave)
        api._hs.get_auth.return_value.get_user_by_req = AsyncMock(
            return_value=SimpleNamespace(user=SimpleNamespace(to_string=lambda: BOT))
        )
        purge = AsyncMock()
        api._hs.get_task_scheduler.return_value.schedule_task = purge
        api._hs.get_clock.return_value.time_msec.return_value = 0
        members = {self.ANNA, BOT, OTHER, *(user for user in failures)}
        module = "synapse_pangea_chat.delete_room.delete_room."
        with (
            patch(
                module + "extract_body_json", AsyncMock(return_value={"room_id": ROOM})
            ),
            patch(module + "get_room_members", AsyncMock(return_value=members)),
            patch(
                module + "user_has_highest_power_level", AsyncMock(return_value=True)
            ),
            patch(module + "cleanup_space_relationships", AsyncMock()),
            patch(module + "respond_with_json") as respond,
        ):
            await DeleteRoom(api, PangeaChatConfig())._async_render_POST(MagicMock())
        self.assertEqual(respond.call_args.args[1:], (200, {"message": "Deleted"}))
        purge.assert_awaited_once()
        return left

    async def test_a_leave_that_failed_is_tried_once_more(self):
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            left = await self.delete({self.ANNA: 1, BOT: 1})
        self.assertEqual(left, [OTHER, self.ANNA, BOT])
        self.assertEqual({r.levelname for r in logs.records}, {"WARNING"})

    async def test_a_member_who_cannot_leave_is_reported(self):
        for failures, stayed in (
            ({self.ANNA: 9, self.FAR: 9}, 1),
            # Accepted: nobody of another server can be removed from here.
            ({self.FAR: 9}, 0),
        ):
            with self.subTest(failures=failures):
                with self.assertLogs(LOGGER, level="WARNING") as logs:
                    left = await self.delete(failures)
                self.assertEqual(
                    left, [OTHER, BOT] if stayed else [self.ANNA, OTHER, BOT]
                )
                self.assertEqual(self.tries.count(self.FAR), 1)
                self.assertEqual(self.tries.count(self.ANNA), 1 + stayed)
                errors = [r for r in logs.records if r.levelname == "ERROR"]
                self.assertEqual([r.args for r in errors], [(ROOM, 1)] * stayed)


class TestIsRateLimited(unittest.TestCase):
    def setUp(self):
        rate_limit.forget_requests()
        self.config = PangeaChatConfig(
            delete_room_requests_per_burst=3,
            delete_room_burst_duration_seconds=60,
        )

    def test_allows_up_to_burst_then_limits(self):
        with patch.object(rate_limit.time, "time", return_value=1000.0):
            for _ in range(3):
                self.assertFalse(is_rate_limited("delete_room", USER, self.config))
            self.assertTrue(is_rate_limited("delete_room", USER, self.config))

    def test_limit_is_per_user(self):
        with patch.object(rate_limit.time, "time", return_value=1000.0):
            for _ in range(3):
                is_rate_limited("delete_room", USER, self.config)
            self.assertFalse(is_rate_limited("delete_room", OTHER, self.config))

    def test_window_expiry_allows_again(self):
        with patch.object(rate_limit.time, "time", return_value=1000.0):
            for _ in range(3):
                is_rate_limited("delete_room", USER, self.config)
            self.assertTrue(is_rate_limited("delete_room", USER, self.config))
        with patch.object(rate_limit.time, "time", return_value=1061.0):
            self.assertFalse(is_rate_limited("delete_room", USER, self.config))


if __name__ == "__main__":
    unittest.main()
