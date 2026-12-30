import asyncio
import unittest
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple, cast
from unittest.mock import AsyncMock, Mock, patch

from synapse.api.errors import Codes, LimitExceededError, SynapseError
from synapse.types import ISynapseThreadlessReactor
from synapse.util.clock import Clock
from synapse.util.duration import Duration
from twisted.internet import defer
from twisted.internet.testing import MemoryReactorClock
from twisted.python.failure import Failure

from synapse_pangea_chat.course_session_admins import course_session_admins
from synapse_pangea_chat.course_session_admins.course_session_admins import (
    CourseSessionAdmins,
    admits_course,
    is_activity_session_type,
    is_first_link,
    mute_rule_conditions,
    with_invite_level,
    with_room_listed,
)
from synapse_pangea_chat.discussion_room.rooms import creation_content

ROOM = "!session:example.com"
OTHER = "!other:example.com"
SPACE = "!course:example.com"
TEACHER = "@teacher:example.com"
CREATOR = "@student:example.com"
BOT = "@bot:example.com"

#: A session's power levels as the client creates one.
SESSION_POWER = {
    "ban": 50,
    "kick": 50,
    "invite": 50,
    "redact": 50,
    "events": {"m.room.power_levels": 100, "m.room.pinned_events": 50},
    "events_default": 0,
    "state_default": 50,
    "users_default": 0,
    "notifications": {"room": 50},
    "users": {CREATOR: 100, BOT: 50},
}


def _event(
    *,
    event_type: str = "m.space.child",
    state_key: Optional[str] = ROOM,
    content: Optional[Dict[str, Any]] = None,
    unsigned: Optional[Dict[str, Any]] = None,
) -> Any:
    return SimpleNamespace(
        type=event_type,
        state_key=state_key,
        content={"via": ["example.com"]} if content is None else content,
        unsigned=unsigned or {},
        is_state=lambda: state_key is not None,
    )


class TestIsActivitySessionType(unittest.TestCase):
    def test_the_clients_session_type_with_and_without_an_activity(self):
        self.assertTrue(is_activity_session_type("p.activity.session:act-1"))
        self.assertTrue(is_activity_session_type("p.activity.session"))

    def test_other_room_types_are_not_sessions(self):
        self.assertFalse(is_activity_session_type("m.space"))
        self.assertFalse(is_activity_session_type("p.analytics"))
        self.assertFalse(is_activity_session_type("p.activity.sessionx"))
        self.assertFalse(is_activity_session_type(None))
        self.assertFalse(is_activity_session_type(7))


class TestIsFirstLink(unittest.TestCase):
    def test_a_new_link_is_the_first(self):
        self.assertTrue(is_first_link(_event()))

    def test_a_link_sent_again_is_not(self):
        # No backfill: an older session's link re-sent replaces an earlier one.
        event = _event(unsigned={"replaces_state": "$earlier"})
        self.assertFalse(is_first_link(event))

    def test_an_unlink_is_not(self):
        self.assertFalse(is_first_link(_event(content={})))

    def test_other_events_are_not(self):
        self.assertFalse(is_first_link(_event(event_type="m.room.member")))
        self.assertFalse(is_first_link(_event(state_key="")))
        self.assertFalse(is_first_link(_event(state_key=None)))


class TestWithRoomListed(unittest.TestCase):
    def test_adds_to_an_empty_list(self):
        self.assertEqual(with_room_listed(None, ROOM), {"room_ids": [ROOM]})

    def test_keeps_the_list_sorted_and_other_keys(self):
        content = {"room_ids": [ROOM], "other": 1}
        self.assertEqual(
            with_room_listed(content, OTHER),
            {"room_ids": sorted([ROOM, OTHER]), "other": 1},
        )

    def test_keeps_rooms_read_back_frozen(self):
        # Synapse's get_global answers frozen data: the list arrives as a tuple,
        # and every room already on it must stay listed.
        self.assertEqual(
            with_room_listed({"room_ids": (ROOM,)}, OTHER),
            {"room_ids": sorted([ROOM, OTHER])},
        )

    def test_an_already_listed_room_writes_nothing(self):
        self.assertIsNone(with_room_listed({"room_ids": [ROOM]}, ROOM))

    def test_malformed_entries_are_dropped_not_raised_on(self):
        self.assertEqual(
            with_room_listed({"room_ids": [ROOM, 3, None]}, OTHER),
            {"room_ids": sorted([ROOM, OTHER])},
        )
        self.assertEqual(
            with_room_listed({"room_ids": "nope"}, ROOM), {"room_ids": [ROOM]}
        )


class TestMuteRule(unittest.TestCase):
    def test_matches_the_room_like_the_apps_mute(self):
        self.assertEqual(
            mute_rule_conditions(ROOM),
            [{"kind": "event_match", "key": "room_id", "pattern": ROOM}],
        )


class TestWithInviteLevel(unittest.TestCase):
    def test_raises_an_admin_below_invite_and_keeps_everything_else(self):
        raised = with_invite_level(SESSION_POWER, TEACHER, frozenset())
        expected = dict(SESSION_POWER)
        expected["users"] = {CREATOR: 100, BOT: 50, TEACHER: 50}
        self.assertEqual(raised, expected)
        # The content read is never changed in place.
        self.assertNotIn(TEACHER, SESSION_POWER["users"])

    def test_an_admin_at_or_above_invite_is_left_alone(self):
        for level in (50, 75, 100):
            with self.subTest(level=level):
                content = {**SESSION_POWER, "users": {CREATOR: 100, TEACHER: level}}
                self.assertIsNone(with_invite_level(content, TEACHER, frozenset()))

    def test_raises_to_the_rooms_own_invite_level(self):
        content = {**SESSION_POWER, "invite": 30, "users": {TEACHER: 10}}
        raised = with_invite_level(content, TEACHER, frozenset())
        self.assertEqual(raised and raised["users"], {TEACHER: 30})

    def test_users_default_counts_as_her_level(self):
        content = {**SESSION_POWER, "users_default": 50, "users": {}}
        self.assertIsNone(with_invite_level(content, TEACHER, frozenset()))

    def test_a_creator_with_creator_power_is_never_listed(self):
        for invite in (50, 150):
            with self.subTest(invite=invite):
                content = {**SESSION_POWER, "invite": invite, "users": {BOT: 50}}
                self.assertIsNone(
                    with_invite_level(content, TEACHER, frozenset({TEACHER}))
                )

    def test_no_power_levels_or_no_invite_level_needs_nothing(self):
        self.assertIsNone(with_invite_level(None, TEACHER, frozenset()))
        content = {k: v for k, v in SESSION_POWER.items() if k != "invite"}
        self.assertIsNone(with_invite_level(content, TEACHER, frozenset()))

    def test_a_missing_or_malformed_users_map_is_started_fresh(self):
        for users in (None, "nope"):
            with self.subTest(users=users):
                content = {**SESSION_POWER, "users": users}
                raised = with_invite_level(content, TEACHER, frozenset())
                self.assertEqual(raised and raised["users"], {TEACHER: 50})


class TestRaiseToInviteLevel(unittest.TestCase):
    """The power-levels write after the join: the merged event, sent as the
    room's creator, once."""

    def setUp(self) -> None:
        self.power: Dict[str, Any] = dict(SESSION_POWER)
        self.membership: Optional[str] = "join"
        self.sent: list = []

        async def membership(user_id: str, room_id: str) -> Any:
            return self.membership, None

        async def room_state(room_id: str, event_filter: Any) -> Dict[Any, Any]:
            return {
                ("m.room.create", ""): self.create,
                ("m.room.power_levels", ""): _ev(self.power, sender=CREATOR),
            }

        async def send(event: Dict[str, Any]) -> None:
            self.sent.append(event)
            self.power = event["content"]

        module: Any = object.__new__(CourseSessionAdmins)
        module._clock = SimpleNamespace(sleep=AsyncMock())
        module._store = Mock(
            get_local_current_membership_for_user_in_room=AsyncMock(
                side_effect=membership
            )
        )
        module._api = Mock(
            get_room_state=AsyncMock(side_effect=room_state),
            create_and_send_event_into_room=AsyncMock(side_effect=send),
        )
        module._room_locks = course_session_admins.Linearizer("test", clock=Mock())
        module._discussion_bot_user_id = BOT
        self.create = _ev({}, sender=CREATOR)
        self.eligible = True

        async def eligible(space_id: str, room_id: str, user_id: str) -> bool:
            return self.eligible

        module._admin_of_linking_course = AsyncMock(side_effect=eligible)
        self.refusal: Optional[str] = None

        async def refusal(space_id: str, room_id: str) -> Optional[str]:
            return self.refusal

        module._not_a_course_session = AsyncMock(side_effect=refusal)
        self.module = module
        self.select = AsyncMock(return_value=CREATOR)

    def _raise(self) -> None:
        with patch.object(course_session_admins, "select_state_sender", self.select):
            asyncio.run(self.module._raise_to_invite_level(SPACE, ROOM, TEACHER))

    def test_sends_the_merged_power_levels_as_the_creator(self):
        with self.assertLogs(course_session_admins.logger, "INFO") as logs:
            self._raise()
        self.assertEqual(len(self.sent), 1)
        event = self.sent[0]
        self.assertEqual(
            {k: event[k] for k in ("type", "room_id", "sender", "state_key")},
            {
                "type": "m.room.power_levels",
                "room_id": ROOM,
                "sender": CREATOR,
                "state_key": "",
            },
        )
        expected = dict(SESSION_POWER)
        expected["users"] = {CREATOR: 100, BOT: 50, TEACHER: 50}
        self.assertEqual(event["content"], expected)
        self.select.assert_awaited_once_with(
            self.module._api, ROOM, "m.room.power_levels"
        )
        raised = [line for line in logs.output if "raised" in line]
        self.assertEqual(len(raised), 1)
        self.assertIn(f"raised {TEACHER} to 50 in {ROOM} as {CREATOR}", raised[0])

    def test_running_again_sends_nothing(self):
        self._raise()
        self._raise()
        self.assertEqual(len(self.sent), 1)

    def test_an_admin_already_at_invite_is_not_written(self):
        self.power = {**SESSION_POWER, "users": {CREATOR: 100, TEACHER: 100}}
        self._raise()
        self.assertEqual(self.sent, [])
        self.select.assert_not_awaited()

    def test_an_admin_not_in_the_room_is_not_written(self):
        for membership in (None, "invite", "leave", "ban"):
            with self.subTest(membership=membership):
                self.membership = membership
                self._raise()
                self.assertEqual(self.sent, [])

    def test_an_admin_no_longer_admin_or_linked_is_not_written(self):
        self.eligible = False
        self._raise()
        self.assertEqual(self.sent, [])
        self.module._admin_of_linking_course.assert_awaited_once_with(
            SPACE, ROOM, TEACHER
        )

    def test_a_room_that_no_longer_admits_the_course_is_not_written(self):
        self.refusal = "its join rule does not admit the course"
        self._raise()
        self.assertEqual(self.sent, [])
        self.module._not_a_course_session.assert_awaited_once_with(SPACE, ROOM)

    def test_eligibility_is_read_again_after_a_rate_limit_wait(self):
        for change in (
            lambda: setattr(self, "membership", "leave"),
            lambda: setattr(self, "membership", "ban"),
            lambda: setattr(self, "eligible", False),
            lambda: setattr(self, "refusal", "its join rule does not admit the course"),
        ):
            with self.subTest():
                self.setUp()
                calls = 0

                async def limited(event: Dict[str, Any], change: Any = change) -> None:
                    nonlocal calls
                    calls += 1
                    change()
                    raise LimitExceededError("test", retry_after_ms=1)

                self.module._api.create_and_send_event_into_room.side_effect = limited
                self._raise()
                self.assertEqual(calls, 1)
                self.assertEqual(self.sent, [])

    def test_an_admin_in_a_discussion_room_is_never_raised(self):
        # Only the bot invites there, at 100: raising an admin to the invite
        # level would hand them the bot's own power.
        self.create = _ev(creation_content(SPACE, "act-1"), sender=BOT)
        self.power = {**SESSION_POWER, "invite": 100, "users": {BOT: 100}}
        self._raise()
        self.assertEqual(self.sent, [])
        self.select.assert_not_awaited()

    def test_a_student_made_room_with_the_discussion_mark_is_raised(self):
        self.create = _ev(creation_content(SPACE, "act-1"), sender=CREATOR)
        self._raise()
        self.assertEqual(len(self.sent), 1)

    def test_a_room_nobody_can_change_raises_without_writing(self):
        self.select = AsyncMock(return_value=None)
        with self.assertRaises(RuntimeError):
            self._raise()
        self.assertEqual(self.sent, [])

    def test_a_rate_limited_write_is_retried_on_fresh_state(self):
        calls = 0
        original = self.module._api.create_and_send_event_into_room.side_effect

        async def limited(event: Dict[str, Any]) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                # Someone else changed the power levels during the wait.
                self.power = {**SESSION_POWER, "users": {CREATOR: 100, "@x:e": 50}}
                raise LimitExceededError("test", retry_after_ms=1)
            await original(event)

        self.module._api.create_and_send_event_into_room.side_effect = limited
        self._raise()
        self.assertEqual(
            self.sent[-1]["content"]["users"],
            {CREATOR: 100, "@x:e": 50, TEACHER: 50},
        )


class TestJoinAdminsRaisesEachJoinedAdmin(unittest.TestCase):
    def _module(self) -> Any:
        module: Any = object.__new__(CourseSessionAdmins)
        module._not_a_course_session = AsyncMock(return_value=None)
        module._course_admins = AsyncMock(return_value=frozenset({TEACHER}))
        module._join_admin = AsyncMock(return_value=True)
        module._raise_to_invite_level = AsyncMock()
        return module

    def test_a_joined_admin_is_raised(self):
        module = self._module()
        self.assertEqual(asyncio.run(module.join_admins(SPACE, ROOM)), [TEACHER])
        module._raise_to_invite_level.assert_awaited_once_with(SPACE, ROOM, TEACHER)

    def test_an_admin_already_in_is_raised_too(self):
        # A backfill reaches admins an earlier join left at the default level.
        module = self._module()
        module._join_admin = AsyncMock(return_value=False)
        self.assertEqual(asyncio.run(module.join_admins(SPACE, ROOM)), [])
        module._raise_to_invite_level.assert_awaited_once_with(SPACE, ROOM, TEACHER)

    def test_a_failed_raise_is_logged_and_keeps_the_join(self):
        module = self._module()
        module._raise_to_invite_level = AsyncMock(side_effect=RuntimeError("nope"))
        capture = Mock()
        with (
            patch.object(course_session_admins, "capture_exception", capture),
            self.assertLogs(course_session_admins.logger, "WARNING") as logs,
        ):
            joined = asyncio.run(module.join_admins(SPACE, ROOM))
        self.assertEqual(joined, [TEACHER])
        self.assertTrue(any("power level failed" in line for line in logs.output))
        capture.assert_called_once()

    def test_the_backfill_raises_admins_in_every_session_it_walks(self):
        module = self._module()
        module._join_admin = AsyncMock(return_value=False)
        rooms = [ROOM, OTHER]
        self.assertEqual(asyncio.run(module.backfill_course(SPACE, rooms)), 0)
        self.assertEqual(
            [c.args for c in module._raise_to_invite_level.await_args_list],
            [(SPACE, ROOM, TEACHER), (SPACE, OTHER, TEACHER)],
        )

    def test_a_failed_join_is_not_raised(self):
        module = self._module()
        module._join_admin = AsyncMock(side_effect=RuntimeError("refused"))
        self.assertEqual(asyncio.run(module.join_admins(SPACE, ROOM)), [])
        module._raise_to_invite_level.assert_not_awaited()

    def test_only_a_refusal_by_the_admins_own_protected_course_is_not_reported(self):
        """SYNAPSE-F2: a managed student who is admin of their own course is
        kept out on purpose. Whatever stops one admin, the next is joined."""

        def refusal(**fields: str) -> SynapseError:
            return SynapseError(
                403,
                "Not allowed to join this room",
                errcode=Codes.FORBIDDEN,
                additional_fields={f"org.pangea.{k}": v for k, v in fields.items()},
            )

        managed = "@managed:example.com"  # before TEACHER in the order joined
        cases = (
            (refusal(control="outside.other_courses", control_by="you"), False),
            (refusal(control="in_course.other_courses", control_by="you"), False),
            (refusal(control="outside.other_courses", control_by="them"), True),
            # Judged as a direct message, before the session names its course.
            (refusal(control="outside.dms", control_by="you"), True),
            (refusal(control="unavailable", control_by="you"), True),
            (refusal(), True),
            (RuntimeError("nope"), True),
        )
        for error, reported in cases:
            with self.subTest(error=repr(error), reported=reported):
                module = self._module()
                module._course_admins = AsyncMock(
                    return_value=frozenset({managed, TEACHER})
                )
                module._join_admin = AsyncMock(side_effect=[error, True])
                with (
                    patch.object(course_session_admins, "capture_exception") as capture,
                    self.assertLogs(course_session_admins.logger, "INFO") as logs,
                ):
                    joined = asyncio.run(module.join_admins(SPACE, ROOM))
                self.assertEqual(joined, [TEACHER])
                module._raise_to_invite_level.assert_awaited_once_with(
                    SPACE, ROOM, TEACHER
                )
                about = "\n".join(line for line in logs.output if managed in line)
                if reported:
                    capture.assert_called_once_with(error)
                    self.assertIn("join failed", about)
                else:
                    capture.assert_not_called()
                    self.assertIn("refused by the control", about)
                    self.assertNotIn("WARNING", about)


class TestAdmitsCourse(unittest.TestCase):
    def _rules(self, join_rule: str, allow_room: Optional[str] = SPACE) -> Any:
        allow = [{"type": "m.room_membership", "room_id": allow_room}]
        return {"join_rule": join_rule, "allow": allow if allow_room else []}

    def test_a_session_restricted_to_this_course_is_admitted(self):
        self.assertTrue(admits_course(self._rules("knock_restricted"), SPACE))
        self.assertTrue(admits_course(self._rules("restricted"), SPACE))

    def test_frozen_allow_lists_are_read(self):
        rules = {
            "join_rule": "knock_restricted",
            "allow": ({"type": "m.room_membership", "room_id": SPACE},),
        }
        self.assertTrue(admits_course(rules, SPACE))

    def test_public_invite_knock_and_other_courses_are_not(self):
        self.assertFalse(admits_course({"join_rule": "public"}, SPACE))
        self.assertFalse(admits_course({"join_rule": "invite"}, SPACE))
        self.assertFalse(admits_course(self._rules("knock"), SPACE))
        self.assertFalse(admits_course(self._rules("public"), SPACE))
        self.assertFalse(admits_course(self._rules("knock_restricted", OTHER), SPACE))
        self.assertFalse(admits_course(self._rules("knock_restricted", None), SPACE))
        self.assertFalse(admits_course(None, SPACE))


def _ev(content: Dict[str, Any], sender: str = TEACHER) -> Any:
    return SimpleNamespace(
        content=content,
        sender=sender,
        room_version=SimpleNamespace(msc4289_creator_power_enabled=False),
    )


class TestEligibilityIsReadBeforeEveryAttempt(unittest.TestCase):
    """An attempt can wait out a rate limit; whatever changed meanwhile is
    honoured on the next attempt."""

    def setUp(self) -> None:
        self.membership: Optional[str] = None
        self.power = 100
        self.linked = True
        self.joins = 0

        async def membership(user_id: str, room_id: str) -> Any:
            return self.membership, None

        async def space_state(room_id: str, event_filter: Any) -> Dict[Any, Any]:
            state: Dict[Any, Any] = {
                ("m.room.create", ""): _ev({"type": "m.space"}),
                ("m.room.power_levels", ""): _ev({"users": {TEACHER: self.power}}),
                ("m.room.member", TEACHER): _ev({"membership": "join"}),
            }
            if self.linked:
                state[("m.space.child", ROOM)] = _ev({"via": ["example.com"]})
            return state

        module: Any = object.__new__(CourseSessionAdmins)
        module._clock = SimpleNamespace(sleep=AsyncMock())
        module._store = Mock(
            get_local_current_membership_for_user_in_room=AsyncMock(
                side_effect=membership
            )
        )
        module._api = Mock(get_room_state=AsyncMock(side_effect=space_state))
        module._user_locks = course_session_admins.Linearizer("test", clock=Mock())
        module._list = AsyncMock()
        module._mute = AsyncMock()
        self.module = module

    async def _run(self, during_wait: Callable[[], None]) -> bool:
        async def join(api: Any, room_id: str, user_id: str) -> None:
            self.joins += 1
            if self.joins == 1:
                during_wait()
                raise LimitExceededError("test", retry_after_ms=1)

        with patch.object(course_session_admins, "server_initiated_join", join):
            return await self.module._join_admin(SPACE, ROOM, TEACHER)

    def _assert_skipped(self, during_wait: Callable[[], None]) -> None:
        self.assertFalse(asyncio.run(self._run(during_wait)))
        self.assertEqual(self.joins, 1)
        # The first attempt muted before its join was refused; like its
        # listing, the mute stays.
        self.module._mute.assert_awaited_once_with(TEACHER, ROOM)

    def test_an_admin_who_left_during_the_wait_is_not_rejoined(self):
        self._assert_skipped(lambda: setattr(self, "membership", "leave"))

    def test_an_admin_banned_during_the_wait_is_not_joined(self):
        self._assert_skipped(lambda: setattr(self, "membership", "ban"))

    def test_an_admin_demoted_during_the_wait_is_not_joined(self):
        self._assert_skipped(lambda: setattr(self, "power", 50))

    def test_a_session_unlinked_during_the_wait_is_not_joined(self):
        self._assert_skipped(lambda: setattr(self, "linked", False))

    def test_with_nothing_changed_the_next_attempt_joins_and_mutes(self):
        self.assertTrue(asyncio.run(self._run(lambda: None)))
        self.assertEqual(self.joins, 2)
        self.module._mute.assert_awaited_with(TEACHER, ROOM)


class TestTheMuteComesBeforeTheJoin(unittest.TestCase):
    """Synapse decides who to notify as each message is created, so a mute
    written after the join would miss any message sent in between."""

    def setUp(self) -> None:
        self.writes: list = []
        module: Any = object.__new__(CourseSessionAdmins)
        module._clock = SimpleNamespace(sleep=AsyncMock())
        module._api = Mock()
        module._still_eligible = AsyncMock(return_value=True)
        module._user_locks = course_session_admins.Linearizer("test", clock=Mock())
        module._list = AsyncMock(side_effect=lambda *_: self.writes.append("list"))
        module._mute = AsyncMock(side_effect=lambda *_: self.writes.append("mute"))
        self.module = module

    def _join_admin(self) -> bool:
        async def join(api: Any, room_id: str, user_id: str) -> None:
            self.writes.append("join")

        with patch.object(course_session_admins, "server_initiated_join", join):
            return asyncio.run(self.module._join_admin(SPACE, ROOM, TEACHER))

    def test_the_room_is_listed_and_muted_before_the_join(self):
        self.assertTrue(self._join_admin())
        self.assertEqual(self.writes, ["list", "mute", "join"])

    def test_a_room_that_could_not_be_muted_is_not_joined(self):
        self.module._mute = AsyncMock(side_effect=RuntimeError("no push rule"))
        with self.assertRaises(RuntimeError):
            self._join_admin()
        self.assertEqual(self.writes, ["list"])


class TestOneTeachersWritesRunOneAtATime(unittest.TestCase):
    """Sessions launched together join the same teacher from concurrent
    background tasks. Synapse's push-rule insert locks and reads all of her
    override rules, so two at once conflict (SerializationFailure, SYNAPSE-F7)
    and the join is lost. Her listing and mute run one session at a time; a
    second teacher's never wait on hers. Driven on a Twisted reactor with
    Synapse's own ``Linearizer``, so the lock is the one production runs."""

    def setUp(self) -> None:
        self.reactor = MemoryReactorClock()
        # A test reactor: it has the time and call-later methods Clock uses,
        # without declaring Synapse's reactor interface.
        self.clock = Clock(
            cast(ISynapseThreadlessReactor, self.reactor), server_name="test"
        )
        self.writes: List[Tuple[str, str, str]] = []
        self.in_flight: Dict[str, int] = {}
        self.most_in_flight: Dict[str, int] = {}
        self.account_data: Dict[str, Any] = {}
        self.joined: List[Tuple[str, str]] = []
        #: A mute held open until the test fires it, by (user, room).
        self.held: Dict[Tuple[str, str], "defer.Deferred[None]"] = {}
        self.failing_mutes: List[Tuple[str, str]] = []
        #: (user, room) pairs no longer eligible: she left, lost admin, or the
        #: course unlinked the room.
        self.ineligible: List[Tuple[str, str]] = []

        async def get_global(user_id: str, data_type: str) -> Any:
            await self._write(user_id, "read", "")
            return self.account_data.get(user_id)

        async def put_global(user_id: str, data_type: str, content: Any) -> None:
            await self._write(user_id, "list", content["room_ids"][-1])
            self.account_data[user_id] = content

        async def add_push_rule(*, user_id: str, rule_id: str, **_: Any) -> None:
            room_id = rule_id.split("/", 2)[2]
            await self._write(user_id, "mute", room_id)
            if (user_id, room_id) in self.failing_mutes:
                raise RuntimeError("could not serialize access")

        module: Any = object.__new__(CourseSessionAdmins)
        module._clock = self.clock
        module._user_locks = course_session_admins.Linearizer(
            "course_session_admins", clock=self.clock
        )

        async def still_eligible(space_id: str, room_id: str, user_id: str) -> bool:
            return (user_id, room_id) not in self.ineligible

        module._still_eligible = still_eligible
        module._api = Mock(
            account_data_manager=SimpleNamespace(
                get_global=get_global, put_global=put_global
            )
        )
        module._store = Mock(add_push_rule=add_push_rule)
        module._push_rules = Mock()
        self.module = module

        async def join(api: Any, room_id: str, user_id: str) -> None:
            await self.clock.sleep(Duration(seconds=0))
            self.joined.append((user_id, room_id))

        # Patched for the whole test: the joins run interleaved.
        joins = patch.object(course_session_admins, "server_initiated_join", join)
        joins.start()
        self.addCleanup(joins.stop)

    async def _write(self, user_id: str, kind: str, room_id: str) -> None:
        """One database write of ``user_id``'s, in flight across a reactor
        turn so that another task's write could start meanwhile."""
        self.in_flight[user_id] = self.in_flight.get(user_id, 0) + 1
        self.most_in_flight[user_id] = max(
            self.most_in_flight.get(user_id, 0), self.in_flight[user_id]
        )
        try:
            await self.clock.sleep(Duration(seconds=0))
            hold = self.held.get((user_id, room_id)) if kind == "mute" else None
            if hold is not None:
                await hold
        finally:
            self.in_flight[user_id] -= 1
        self.writes.append((user_id, kind, room_id))

    def _start(self, user_id: str, room_id: str) -> List[Any]:
        out: List[Any] = []
        defer.ensureDeferred(self.module._join_admin(SPACE, room_id, user_id)).addBoth(
            out.append
        )
        return out

    def _pump(self) -> None:
        for _ in range(200):
            self.reactor.advance(0)

    def test_one_teachers_sessions_list_and_mute_one_after_another(self):
        rooms = [f"!session{i}:example.com" for i in range(6)]
        results = [self._start(TEACHER, room) for room in rooms]
        self._pump()

        self.assertEqual(results, [[True]] * len(rooms))
        self.assertEqual(self.most_in_flight[TEACHER], 1)
        # Each session's read, listing and mute ran together, none interleaved.
        for i in range(0, len(self.writes), 3):
            _, room = self.writes[i + 1][1:]
            self.assertEqual(
                self.writes[i : i + 3],
                [
                    (TEACHER, "read", ""),
                    (TEACHER, "list", room),
                    (TEACHER, "mute", room),
                ],
            )
        self.assertEqual(sorted(r for _, k, r in self.writes if k == "mute"), rooms)
        self.assertEqual(self.account_data[TEACHER]["room_ids"], sorted(rooms))
        self.assertEqual(sorted(self.joined), sorted((TEACHER, r) for r in rooms))

    def test_another_teacher_never_waits_on_hers(self):
        other_teacher = "@other_teacher:example.com"
        self.held[(TEACHER, ROOM)] = defer.Deferred()
        held = self._start(TEACHER, ROOM)
        other = self._start(other_teacher, OTHER)
        self._pump()

        self.assertEqual(held, [])
        self.assertEqual(other, [True])
        self.assertEqual(self.joined, [(other_teacher, OTHER)])

        self.held[(TEACHER, ROOM)].callback(None)
        self._pump()
        self.assertEqual(held, [True])

    def test_eligibility_is_read_after_her_lock_is_taken(self):
        """A session queued behind her earlier ones can wait a long time; what
        changed meanwhile is seen before it lists, mutes or joins."""
        self.held[(TEACHER, ROOM)] = defer.Deferred()
        first = self._start(TEACHER, ROOM)
        second = self._start(TEACHER, OTHER)
        self._pump()
        self.assertEqual((first, second), ([], []))
        self.assertTrue(self.module._user_locks.is_queued(TEACHER))

        self.ineligible.append((TEACHER, OTHER))
        self.held[(TEACHER, ROOM)].callback(None)
        self._pump()

        self.assertEqual((first, second), ([True], [False]))
        self.assertEqual(self.account_data[TEACHER]["room_ids"], [ROOM])
        self.assertEqual([r for _, k, r in self.writes if k == "mute"], [ROOM])
        self.assertEqual(self.joined, [(TEACHER, ROOM)])

    def test_a_failed_mute_does_not_hold_up_her_next_session(self):
        self.failing_mutes.append((TEACHER, ROOM))
        failed = self._start(TEACHER, ROOM)
        after = self._start(TEACHER, OTHER)
        self._pump()

        self.assertEqual(len(failed), 1)
        self.assertIsInstance(failed[0], Failure)
        self.assertIsInstance(failed[0].value, RuntimeError)
        self.assertEqual(after, [True])
        self.assertEqual(self.joined, [(TEACHER, OTHER)])


class TestBackfillCourse(unittest.TestCase):
    def _module(self, join_admins: Any) -> Any:
        module: Any = object.__new__(CourseSessionAdmins)
        module.join_admins = AsyncMock(side_effect=join_admins)
        return module

    def test_counts_joins_and_one_failing_room_does_not_stop_the_rest(self):
        async def join_admins(space_id: str, session_id: str) -> Any:
            if session_id == OTHER:
                raise RuntimeError("boom")
            return [TEACHER]

        module = self._module(join_admins)
        rooms = [ROOM, OTHER, "!third:example.com"]
        self.assertEqual(asyncio.run(module.backfill_course(SPACE, rooms)), 2)
        self.assertEqual(module.join_admins.await_count, 3)

    def test_a_course_with_nothing_left_to_do_makes_no_joins(self):
        module = self._module(lambda space_id, session_id: [])
        self.assertEqual(asyncio.run(module.backfill_course(SPACE, [ROOM])), 0)


class TestCourseSessions(unittest.TestCase):
    def test_only_live_links_to_course_sessions_are_walked(self):
        linked = {
            ("m.space.child", ROOM): _ev({"via": ["example.com"]}),
            ("m.space.child", OTHER): _ev({"via": ["example.com"]}),
            ("m.space.child", "!gone:example.com"): _ev({}),
        }
        module: Any = object.__new__(CourseSessionAdmins)
        module._api = Mock(get_room_state=AsyncMock(return_value=linked))

        async def refusal(space_id: str, room_id: str) -> Optional[str]:
            return None if room_id == ROOM else "not an activity session"

        module._not_a_course_session = AsyncMock(side_effect=refusal)
        self.assertEqual(asyncio.run(module.course_sessions(SPACE)), [ROOM])
        checked = {c.args[1] for c in module._not_a_course_session.await_args_list}
        self.assertNotIn("!gone:example.com", checked)


def _module_on(instance: str, writer: str = "master") -> Any:
    """A module built as Synapse builds it, on ``instance`` of a homeserver
    whose push rules writer is ``writer``."""
    hs = Mock()
    hs.get_instance_name.return_value = instance
    hs.config.worker.writers.push_rules = [writer]
    return CourseSessionAdmins(Mock(_hs=hs))


class TestOnlyThePushRulesWriterJoins(unittest.TestCase):
    """The hook fires on every Synapse process, but a push rule can only be
    written on the push rules writer: that one process does all the work."""

    def _link_session(self, instance: str, writer: str) -> Any:
        module = _module_on(instance, writer)
        module._not_a_course_session = AsyncMock(return_value=None)
        module._course_admins = AsyncMock(return_value=frozenset({TEACHER}))
        module._still_eligible = AsyncMock(return_value=True)
        module._list = AsyncMock()
        module._mute = AsyncMock()
        module._raise_to_invite_level = AsyncMock()
        join = AsyncMock()
        scheduled: list = []
        module._clock.call_later = Mock(
            side_effect=lambda _delay, f, *args: scheduled.append((f, args))
        )
        module._api.run_as_background_process = lambda _desc, func, *args: func(*args)

        async def run() -> None:
            await module.on_new_event(
                SimpleNamespace(**vars(_event()), room_id=SPACE, event_id="$e"), {}
            )
            for f, args in scheduled:
                await f(*args)

        with patch.object(course_session_admins, "server_initiated_join", join):
            asyncio.run(run())
        module.join = join
        return module

    def test_another_process_does_no_join_list_or_mute(self):
        for instance, writer in (("generic-0", "master"), ("master", "pushw")):
            with self.subTest(instance=instance, writer=writer):
                module = self._link_session(instance, writer)
                module._course_admins.assert_not_awaited()
                module._raise_to_invite_level.assert_not_awaited()
                module._list.assert_not_awaited()
                module.join.assert_not_awaited()
                module._mute.assert_not_awaited()

    def test_the_push_rules_writer_lists_joins_and_mutes(self):
        for writer in ("master", "pushw"):
            with self.subTest(writer=writer):
                module = self._link_session(writer, writer)
                module._list.assert_awaited_once_with(TEACHER, ROOM)
                module.join.assert_awaited_once()
                self.assertEqual(module.join.await_args.args[1:], (ROOM, TEACHER))
                module._mute.assert_awaited_once_with(TEACHER, ROOM)
                module._raise_to_invite_level.assert_awaited_once_with(
                    SPACE, ROOM, TEACHER
                )


class TestBackfillRunsOnlyOnThePushRulesWriter(unittest.TestCase):
    def _post(self, instance: str, writer: str) -> Any:
        module = _module_on(instance, writer)
        module.is_space = AsyncMock(return_value=True)
        module.course_sessions = AsyncMock(return_value=[ROOM])
        api = Mock(is_user_admin=AsyncMock(return_value=True))
        resource = course_session_admins.BackfillCourseSessionAdmins(api, module)
        resource._auth = Mock(get_user_by_req=AsyncMock(return_value=Mock()))
        respond = Mock()
        with (
            patch.object(
                course_session_admins,
                "extract_body_json",
                AsyncMock(return_value={"room_id": SPACE}),
            ),
            patch.object(course_session_admins, "respond_with_json", respond),
        ):
            asyncio.run(resource._async_render_POST(Mock()))
        return SimpleNamespace(api=api, module=module, code=respond.call_args.args[1])

    def test_another_process_refuses_and_schedules_nothing(self):
        for instance, writer in (("generic-0", "master"), ("master", "pushw")):
            with self.subTest(instance=instance, writer=writer):
                posted = self._post(instance, writer)
                self.assertEqual(posted.code, 421)
                posted.module.course_sessions.assert_not_awaited()
                posted.api.run_as_background_process.assert_not_called()

    def test_the_push_rules_writer_schedules_the_backfill(self):
        for writer in ("master", "pushw"):
            with self.subTest(writer=writer):
                posted = self._post(writer, writer)
                self.assertEqual(posted.code, 202)
                posted.api.run_as_background_process.assert_called_once()


if __name__ == "__main__":
    unittest.main()
