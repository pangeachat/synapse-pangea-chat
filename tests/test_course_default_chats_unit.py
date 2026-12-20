import unittest
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

from synapse.api.errors import Codes, SynapseError

from synapse_pangea_chat.announcements_entry import is_announcements_entry
from synapse_pangea_chat.course_default_chats import course_default_chats as cdc
from synapse_pangea_chat.course_default_chats.course_default_chats import (
    ChatRecoveryPlan,
    ChatState,
    RecoveryRefused,
    SpaceRoster,
    admins_to_demote,
    admins_to_promote,
    is_default_chat_alias,
    owned_by_space_admin,
    plan_recovery,
)
from synapse_pangea_chat.protected_refusal import CONTROL_BY_FIELD, CONTROL_FIELD

TEACHER = "@teacher:example.com"
CO_TEACHER = "@co:example.com"
STUDENT = "@student:example.com"
OUTSIDER = "@outsider:example.com"


class TestIsDefaultChatAlias(unittest.TestCase):
    def test_the_client_prefixes_on_the_localpart(self):
        self.assertTrue(is_default_chat_alias("#announcementsChat_abc_1:example.com"))
        self.assertTrue(is_default_chat_alias("#introductionChat_abc_1:example.com"))

    def test_other_aliases_and_shapes_are_not(self):
        self.assertFalse(is_default_chat_alias("#general:example.com"))
        self.assertFalse(is_default_chat_alias("#myannouncementsChat:example.com"))
        self.assertFalse(is_default_chat_alias("announcementsChat_abc:example.com"))
        self.assertFalse(is_default_chat_alias(None))
        self.assertFalse(is_default_chat_alias(42))


class TestAdminMirror(unittest.TestCase):
    def test_space_admins_below_admin_power_are_promoted(self):
        users = {TEACHER: 100, CO_TEACHER: 50}
        self.assertEqual(
            admins_to_promote(users, 0, frozenset({TEACHER, CO_TEACHER}), frozenset()),
            [CO_TEACHER],
        )

    def test_a_creator_with_immutable_power_is_left_alone(self):
        self.assertEqual(
            admins_to_promote({}, 0, frozenset({TEACHER}), frozenset({TEACHER})), []
        )

    def test_joined_members_who_lost_space_admin_are_demoted(self):
        users = {TEACHER: 100, CO_TEACHER: 100, STUDENT: 50, OUTSIDER: 100}
        demoted = admins_to_demote(
            users,
            0,
            chat_joined=frozenset({TEACHER, CO_TEACHER, STUDENT, OUTSIDER}),
            space_members=frozenset({TEACHER, CO_TEACHER, STUDENT}),
            space_admins=frozenset({TEACHER}),
            immutable=frozenset(),
        )
        # The co-teacher lost admin on the space. The student was never an
        # admin, and the outsider is not a space member, so neither is touched.
        self.assertEqual(demoted, [CO_TEACHER])

    def test_a_member_who_left_the_chat_is_not_demoted(self):
        users = {CO_TEACHER: 100}
        demoted = admins_to_demote(
            users,
            0,
            chat_joined=frozenset(),
            space_members=frozenset({CO_TEACHER}),
            space_admins=frozenset(),
            immutable=frozenset(),
        )
        self.assertEqual(demoted, [])

    def test_non_integer_power_reads_as_default(self):
        self.assertEqual(
            admins_to_promote({TEACHER: "lots"}, 0, frozenset({TEACHER}), frozenset()),
            [TEACHER],
        )


class TestChatState(unittest.TestCase):
    def test_reads_users_default_and_joined(self):
        state = ChatState(
            power_content={"users": {TEACHER: 100}, "users_default": 10},
            memberships={TEACHER: "join", STUDENT: "leave"},
            immutable=frozenset(),
        )
        self.assertEqual(state.users, {TEACHER: 100})
        self.assertEqual(state.users_default, 10)
        self.assertEqual(state.joined, frozenset({TEACHER}))

    def test_missing_power_levels_read_as_empty(self):
        state = ChatState(power_content={}, memberships={}, immutable=frozenset())
        self.assertEqual(state.users, {})
        self.assertEqual(state.users_default, 0)


if __name__ == "__main__":
    unittest.main()


class TestOwnedBySpaceAdmin(unittest.TestCase):
    def _chat(self, creator, users):
        return ChatState(
            power_content={"users": users},
            memberships={},
            immutable=frozenset(),
            creator=creator,
        )

    def test_a_chat_a_space_admin_created_is_theirs(self):
        chat = self._chat(TEACHER, {TEACHER: 100})
        self.assertTrue(owned_by_space_admin(chat, frozenset({TEACHER})))

    def test_a_chat_a_space_admin_already_runs_is_theirs(self):
        chat = self._chat(STUDENT, {STUDENT: 100, CO_TEACHER: 100})
        self.assertTrue(owned_by_space_admin(chat, frozenset({CO_TEACHER})))

    def test_a_students_prefixed_room_is_not(self):
        chat = self._chat(STUDENT, {STUDENT: 100})
        self.assertFalse(owned_by_space_admin(chat, frozenset({TEACHER})))

    def test_a_creator_who_stopped_being_an_admin_does_not_count(self):
        chat = self._chat(CO_TEACHER, {CO_TEACHER: 100})
        self.assertFalse(owned_by_space_admin(chat, frozenset({TEACHER})))


def _is_local(user_id):
    return user_id.endswith(":example.com")


class TestPlanRecovery(unittest.TestCase):
    """The dead chat: its creator (a space admin) left, and the members still
    in it hold no power, so nobody can let anyone in."""

    def _dead_chat(self, memberships=None, users=None, creator=TEACHER):
        return ChatState(
            power_content={
                "users": {TEACHER: 100} if users is None else users,
                "invite": 50,
            },
            memberships=(
                {TEACHER: "leave", STUDENT: "join"}
                if memberships is None
                else memberships
            ),
            immutable=frozenset(),
            creator=creator,
        )

    def _roster(self, admins=frozenset({TEACHER, CO_TEACHER})):
        return SpaceRoster(members=admins | {STUDENT}, admins=admins)

    def _refusal(self, chat, user_id, roster=None):
        with self.assertRaises(RecoveryRefused) as raised:
            plan_recovery(chat, roster or self._roster(), user_id, _is_local)
        return raised.exception.reason

    def test_an_admin_who_left_but_still_holds_power_needs_only_the_join(self):
        plan = plan_recovery(self._dead_chat(), self._roster(), TEACHER, _is_local)
        self.assertEqual(plan, ChatRecoveryPlan(join=True, promote=False))

    def test_another_space_admin_needs_the_join_and_the_promotion(self):
        plan = plan_recovery(self._dead_chat(), self._roster(), CO_TEACHER, _is_local)
        self.assertEqual(plan, ChatRecoveryPlan(join=True, promote=True))

    def test_a_space_admin_already_in_the_chat_without_power_is_only_promoted(self):
        chat = self._dead_chat(memberships={CO_TEACHER: "join", STUDENT: "join"})
        plan = plan_recovery(chat, self._roster(), CO_TEACHER, _is_local)
        self.assertEqual(plan, ChatRecoveryPlan(join=False, promote=True))

    def test_a_chat_someone_can_still_let_members_in_goes_to_the_repair(self):
        chat = self._dead_chat(users={TEACHER: 100, STUDENT: 50})
        self.assertEqual(self._refusal(chat, CO_TEACHER), "chat_has_admin")

    def test_only_a_space_admin_can_be_restored(self):
        self.assertEqual(self._refusal(self._dead_chat(), STUDENT), "not_space_admin")

    def test_a_banned_space_admin_is_not_let_back_in(self):
        chat = self._dead_chat(memberships={CO_TEACHER: "ban", STUDENT: "join"})
        self.assertEqual(self._refusal(chat, CO_TEACHER), "banned")

    def test_a_chat_with_members_on_another_server_is_refused(self):
        chat = self._dead_chat(
            memberships={STUDENT: "join", "@guest:elsewhere.org": "join"}
        )
        self.assertEqual(self._refusal(chat, TEACHER), "remote_members")

    def test_a_room_that_is_not_the_space_admins_own_is_refused(self):
        chat = self._dead_chat(users={}, creator=STUDENT)
        self.assertEqual(self._refusal(chat, TEACHER), "not_a_default_chat")

    def test_a_chat_with_no_current_state_is_refused(self):
        chat = ChatState(power_content={}, memberships={}, immutable=frozenset())
        self.assertEqual(self._refusal(chat, TEACHER), "no_current_state")


# -- The sync against the Protected course controls (synapse-pangea-chat#463) --

SPACE = "!space:example.com"
CHAT = "!announcements:example.com"
MODULE = "synapse_pangea_chat.course_default_chats.course_default_chats"


def _control_refusal(message: str = "Not allowed to join this room") -> SynapseError:
    """A refusal by the Protected course controls, as Synapse raises it from
    the spam checker's answer (controls.refused)."""
    return SynapseError(
        403,
        message,
        errcode=Codes.FORBIDDEN,
        additional_fields={
            CONTROL_FIELD: "in_course.other_courses",
            CONTROL_BY_FIELD: "you",
        },
    )


def _syncer(background: bool = True) -> Any:
    api = MagicMock()
    api.should_run_background_tasks.return_value = background
    api.is_mine.side_effect = _is_local
    syncer = cdc.CourseDefaultChats(api)
    syncer._store = MagicMock()
    syncer._store.get_local_current_membership_for_user_in_room = AsyncMock(
        return_value=(None, None)
    )
    # Introductions unless a test says otherwise.
    syncer._store.get_aliases_for_room = AsyncMock(
        return_value=["#introductionChat_x_1:example.com"]
    )
    api.update_room_membership = AsyncMock()
    return syncer


def _admitting_chat() -> ChatState:
    return ChatState(
        power_content={"users": {TEACHER: 100}, "invite": 50},
        memberships={TEACHER: "join"},
        immutable=frozenset(),
        creator=TEACHER,
    )


class TestJoinRefusedByAControl(unittest.IsolatedAsyncioTestCase):
    """A join the course's own controls refuse is an expected result: recorded,
    never retried as an invite, never sent to Sentry."""

    async def _join(
        self, join_error: Exception, invite_error: Optional[Exception] = None
    ):
        syncer = _syncer()
        if invite_error is not None:
            syncer._api.update_room_membership.side_effect = invite_error
        report = cdc.ChatSyncReport(chat_id=CHAT)
        inviter = MagicMock()
        inviter.to_string.return_value = TEACHER
        with (
            patch(f"{MODULE}.server_initiated_join", AsyncMock(side_effect=join_error)),
            patch(f"{MODULE}.get_inviter_user", AsyncMock(return_value=inviter)),
            patch(f"{MODULE}._capture_exception") as captured,
        ):
            await syncer._join_member(CHAT, STUDENT, _admitting_chat(), report, True)
        return syncer, report, captured

    async def test_a_control_refusal_is_recorded_without_invite_or_sentry(self):
        syncer, report, captured = await self._join(_control_refusal())
        syncer._api.update_room_membership.assert_not_awaited()
        captured.assert_not_called()
        self.assertEqual(report.failed, [])
        self.assertEqual(report.joined, [])
        self.assertEqual(
            report.refused,
            [
                {
                    "user_id": STUDENT,
                    "step": "join",
                    "control": "in_course.other_courses",
                }
            ],
        )

    async def test_any_other_403_still_falls_back_to_an_invite(self):
        # A chat made before the restricted join rule: the join is refused
        # by the room, not by a control, and an invite lets the member in.
        plain = SynapseError(403, "You are not invited to this room.")
        syncer, report, captured = await self._join(plain)
        syncer._api.update_room_membership.assert_awaited_once()
        self.assertEqual(report.refused, [])

    async def test_an_invite_refused_by_a_control_is_recorded_too(self):
        plain = SynapseError(403, "You are not invited to this room.")
        syncer, report, captured = await self._join(
            plain, _control_refusal("Invites have been disabled on this server")
        )
        captured.assert_not_called()
        self.assertEqual(report.failed, [])
        self.assertEqual(
            [r["user_id"] for r in report.refused],
            [STUDENT],
        )

    async def test_a_real_failure_is_still_reported(self):
        syncer, report, captured = await self._join(RuntimeError("database down"))
        captured.assert_called_once()
        self.assertEqual([f["user_id"] for f in report.failed], [STUDENT])
        self.assertEqual(report.refused, [])

    async def test_a_control_refusal_text_alone_is_not_taken_for_one(self):
        # Told apart by the control the refusal carries, not by its wording.
        worded = SynapseError(403, "Invites have been disabled on this server")
        syncer, report, captured = await self._join(
            SynapseError(403, "You are not invited to this room."), worded
        )
        captured.assert_called_once()
        self.assertEqual(report.refused, [])

    async def test_a_power_change_refused_by_a_control_is_not_reported(self):
        syncer = _syncer()
        report = cdc.ChatSyncReport(chat_id=CHAT)
        with patch(f"{MODULE}._capture_exception") as captured:
            syncer._record_failure(report, CO_TEACHER, _control_refusal(), "demote")
        captured.assert_not_called()
        self.assertEqual(report.failed, [])
        self.assertEqual(
            report.refused,
            [
                {
                    "user_id": CO_TEACHER,
                    "step": "demote",
                    "control": "in_course.other_courses",
                }
            ],
        )


class TestOneProcessRunsTheHook(unittest.TestCase):
    """Synapse calls on_new_event in every process; only the one that runs
    background tasks syncs, so a refusal or failure is handled once."""

    def test_the_background_tasks_process_registers_the_hook(self):
        syncer = _syncer(background=True)
        syncer._api.register_third_party_rules_callbacks.assert_called_once_with(
            on_new_event=syncer.on_new_event
        )

    def test_other_processes_do_not(self):
        syncer = _syncer(background=False)
        syncer._api.register_third_party_rules_callbacks.assert_not_called()


def _management_event(content: Any, replaces_state: Optional[str] = "$prev"):
    event = MagicMock()
    event.is_state.return_value = True
    event.type = "pangea.course_management"
    event.state_key = ""
    event.room_id = SPACE
    event.event_id = "$new"
    event.content = content
    event.unsigned = (
        {} if replaces_state is None else {"replaces_state": replaces_state}
    )
    return event


OFF = {"protected": True, "in_course": {"other_courses": False}}
ON = {"protected": True, "in_course": {"other_courses": True}}


class TestChatsTurnedBackOn(unittest.IsolatedAsyncioTestCase):
    """Turning "Course chats and sessions" back on adds the members it kept
    out to the course's default chats."""

    async def test_the_hook_hands_a_management_change_to_the_background(self):
        syncer = _syncer()
        with patch.object(syncer, "_in_background") as background:
            await syncer.on_new_event(_management_event(ON), {})
        background.assert_called_once_with(
            "management", syncer.sync_kept_out, SPACE, ON, "$prev"
        )

    async def _kept_out(self, content: Any, previous: Optional[Any]):
        syncer = _syncer()
        prev = None
        if previous is not None:
            prev = MagicMock()
            prev.content = previous
        syncer._store.get_event = AsyncMock(return_value=prev)
        roster = SpaceRoster(
            members=frozenset({TEACHER, STUDENT, OUTSIDER}),
            admins=frozenset({TEACHER}),
        )
        chat = ChatState(
            power_content={"users": {TEACHER: 100}, "invite": 50},
            # The outsider joined the chat once and left; the student never
            # got in, because the switch refused them.
            memberships={TEACHER: "join", OUTSIDER: "leave"},
            immutable=frozenset(),
            creator=TEACHER,
        )
        syncer._space_roster = AsyncMock(return_value=roster)
        syncer._default_chat_ids = AsyncMock(return_value=[CHAT])
        syncer._chat_state = AsyncMock(return_value=chat)
        syncer._join_member = AsyncMock()
        syncer._promote_admins = AsyncMock(return_value=chat)
        syncer._demote_admins = AsyncMock()

        class _Queue:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *exc):
                return None

        syncer._chat_locks = MagicMock()
        syncer._chat_locks.queue.return_value = _Queue()
        result = await syncer.sync_kept_out(SPACE, content, "$prev")
        joined = [c.args[1] for c in syncer._join_member.await_args_list]
        return result, joined

    async def test_off_to_on_joins_the_members_kept_out(self):
        result, joined = await self._kept_out(ON, OFF)
        self.assertIsNotNone(result)
        # Only the member never in the chat: one who left stays out.
        self.assertEqual(joined, [STUDENT])

    async def test_a_course_no_longer_protected_counts_as_on(self):
        result, joined = await self._kept_out({"protected": False}, OFF)
        self.assertEqual(joined, [STUDENT])

    async def test_on_to_on_does_nothing(self):
        result, joined = await self._kept_out(ON, ON)
        self.assertIsNone(result)
        self.assertEqual(joined, [])

    async def test_still_off_does_nothing(self):
        result, joined = await self._kept_out(OFF, OFF)
        self.assertIsNone(result)
        self.assertEqual(joined, [])

    async def test_a_first_management_event_does_nothing(self):
        result, joined = await self._kept_out(ON, None)
        self.assertIsNone(result)
        self.assertEqual(joined, [])


class TestAnnouncementsJoinedPastTheSwitch(unittest.IsolatedAsyncioTestCase):
    """The sync's join to Announcements is made as the module's own
    Announcements entry, which the controls let past "Course chats and
    sessions"; any other default chat is joined as before."""

    async def _entry_seen(self, alias: str) -> bool:
        syncer = _syncer()
        syncer._store.get_aliases_for_room = AsyncMock(return_value=[alias])
        seen = []

        async def join(_api: Any, room_id: str, user_id: str) -> None:
            seen.append(is_announcements_entry(user_id, room_id))

        with patch(f"{MODULE}.server_initiated_join", join):
            await syncer._join(CHAT, STUDENT, invited=False)
        self.assertEqual(len(seen), 1)
        return seen[0]

    async def test_announcements(self):
        self.assertTrue(await self._entry_seen("#announcementsChat_x_1:example.com"))

    async def test_introductions(self):
        self.assertFalse(await self._entry_seen("#introductionChat_x_1:example.com"))

    def test_nothing_is_exempt_outside_the_sync(self):
        self.assertFalse(is_announcements_entry(STUDENT, CHAT))
