"""A suspended student's plain text to a course admin or Pangea support
(pangeachat/.github#1054, ``suspended_message.py``): every guard that keeps
the route to existing one-to-one chats with those people, the exact content
it sends, Synapse's refusals passed through, and logs without IDs or text.

The room reads and the send are doubles; the real ones run in
``test_suspended_message_e2e``.
"""

from __future__ import annotations

import logging
import unittest
from types import SimpleNamespace
from typing import Any, Collection, Dict, List, Optional, Tuple

from synapse.api.errors import Codes, LimitExceededError, ShadowBanError, SynapseError
from synapse.synapse_rust.events import EventInternalMetadata
from synapse.types import Requester, create_requester

from synapse_pangea_chat.student_invitations.controls import Managing
from synapse_pangea_chat.student_invitations.suspended_message import (
    MAX_BODY_CHARS,
    MAX_TXN_ID_CHARS,
    Flight,
    RoomFacts,
    SupportChat,
    SuspendedMessages,
    support_accounts,
)

STUDENT = "@student:x"
ADMIN = "@admin:x"
OTHER_ADMIN = "@other-admin:x"
MATE = "@mate:x"
SUPPORT = "@support:x"
TEAM = "@team:x"
BOT = "@bot:x"
COURSE = "!course:x"
OTHER_COURSE = "!other-course:x"
OWN_COURSE = "!own-course:x"
DM = "!dm:x"
LOGGER = "synapse.module.synapse_pangea_chat"


def dm_facts(other: str = ADMIN, **changes: Any) -> RoomFacts:
    facts = RoomFacts(
        is_space=False,
        join_rule="invite",
        encrypted=False,
        present={STUDENT: "join", other: "join"},
    )
    return facts._replace(**changes)


class Rooms:
    def __init__(self) -> None:
        self.facts_by_room: Dict[str, Optional[RoomFacts]] = {DM: dm_facts()}
        self.direct_by_user: Dict[str, Any] = {STUDENT: {ADMIN: [DM]}}
        self.fail = False

    async def facts(self, room_id: str) -> Optional[RoomFacts]:
        if self.fail:
            raise RuntimeError(f"database down reading {room_id}")
        return self.facts_by_room.get(room_id)

    async def direct(self, user_id: str) -> Any:
        return self.direct_by_user.get(user_id)


class Sender:
    def __init__(self) -> None:
        self.sent: List[Tuple[Requester, str, str, str]] = []
        self.error: Optional[BaseException] = None

    async def send(
        self, requester: Requester, room_id: str, body: str, txn_id: str
    ) -> str:
        if self.error is not None:
            raise self.error
        self.sent.append((requester, room_id, body, txn_id))
        return "$sent"


class TestSuspendedMessage(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.suspended = {STUDENT}
        # Who each Protected course manages, and its admins.
        self.managed: Dict[str, List[Managing]] = {
            STUDENT: [
                Managing(COURSE, {}, False),
                # A course the student is an admin of: its admins are peers.
                Managing(OWN_COURSE, {}, True),
            ]
        }
        self.admins = {(COURSE, ADMIN), (OTHER_COURSE, OTHER_ADMIN), (OWN_COURSE, MATE)}
        self.rooms = Rooms()
        self.sender = Sender()
        self.messages = SuspendedMessages(
            is_suspended=self._is_suspended,
            managing=self._managing,
            is_course_admin=self._is_course_admin,
            support=support_accounts([SUPPORT, BOT]),
            rooms=self.rooms,
            sender=self.sender,
        )

    async def _is_suspended(self, user_id: str) -> bool:
        return user_id in self.suspended

    async def _managing(self, user_ids: Collection[str]) -> Dict[str, List[Managing]]:
        return {u: self.managed[u] for u in user_ids if u in self.managed}

    async def _is_course_admin(self, room_id: str, user_id: str) -> bool:
        return (room_id, user_id) in self.admins

    def requester(self, device: Optional[str] = "DEVICE") -> Requester:
        return create_requester(STUDENT, device_id=device)

    async def send(self, body: Any, device: Optional[str] = "DEVICE") -> Any:
        return await self.messages.send(self.requester(device), body)

    def body(self, **changes: Any) -> Dict[str, Any]:
        return {"room_id": DM, "body": "Can you help?", "txn_id": "t1", **changes}

    def refused(self, result: Any) -> None:
        self.assertEqual(result[0], 403, result)
        self.assertEqual(
            result[1]["errcode"], "ORG.PANGEA.SUSPENDED_MESSAGE_NOT_ALLOWED"
        )
        self.assertEqual(self.sender.sent, [])

    # --- what it sends ---

    async def test_sends_plain_text_as_the_student_to_a_managing_admin(self) -> None:
        self.assertEqual(await self.send(self.body()), (200, {"event_id": "$sent"}))
        [(requester, room, body, txn)] = self.sender.sent
        self.assertEqual(
            (requester.user.to_string(), requester.device_id, room, body, txn),
            (STUDENT, "DEVICE", DM, "Can you help?", "t1"),
        )

    async def test_sends_only_the_body_whatever_else_comes(self) -> None:
        html = "<b>hi</b> @room"
        result = await self.send(
            self.body(
                body=html,
                msgtype="m.image",
                format="org.matrix.custom.html",
                formatted_body="<a href='x'>x</a>",
                **{"m.relates_to": {"rel_type": "m.replace", "event_id": "$x"}},
            )
        )
        self.assertEqual(result[0], 200)
        # The double receives only the text; the content built from it is
        # ``plain_text``, pinned below.
        self.assertEqual([sent[2] for sent in self.sender.sent], [html])

    def test_the_content_is_plain_text_only(self) -> None:
        from synapse_pangea_chat.student_invitations.suspended_message import (
            plain_text,
        )

        self.assertEqual(plain_text("hi"), {"msgtype": "m.text", "body": "hi"})

    async def test_support_is_reachable_without_any_managing_course(self) -> None:
        self.managed = {}
        self.rooms.facts_by_room[DM] = dm_facts(SUPPORT)
        self.rooms.direct_by_user[STUDENT] = {SUPPORT: [DM]}
        self.assertEqual((await self.send(self.body()))[0], 200)

    # --- the account ---

    async def test_an_account_not_suspended_sends_normally(self) -> None:
        self.suspended = set()
        result = await self.send(self.body())
        self.assertEqual(result[0], 409)
        self.assertEqual(result[1]["errcode"], "ORG.PANGEA.NOT_SUSPENDED")
        self.assertEqual(self.sender.sent, [])

    async def test_a_token_without_a_device_is_refused(self) -> None:
        self.assertEqual((await self.send(self.body(), device=None))[0], 400)
        self.assertEqual(self.sender.sent, [])

    # --- the request ---

    async def test_malformed_requests_are_refused(self) -> None:
        body: Any
        for body in (
            None,
            [],
            self.body(room_id="not-a-room"),
            self.body(room_id=None),
            self.body(body=None),
            self.body(body=7),
            self.body(body=""),
            self.body(body=" \n\t "),
            self.body(body="x" * (MAX_BODY_CHARS + 1)),
            self.body(txn_id=None),
            self.body(txn_id=""),
            self.body(txn_id=3),
            self.body(txn_id="t" * (MAX_TXN_ID_CHARS + 1)),
        ):
            with self.subTest(body=body):
                result = await self.send(body)
                self.assertEqual(result[0], 400, result)
                self.assertEqual(result[1]["errcode"], Codes.INVALID_PARAM)
        self.assertEqual(self.sender.sent, [])

    async def test_the_longest_body_is_sent(self) -> None:
        body = "x" * MAX_BODY_CHARS
        self.assertEqual((await self.send(self.body(body=body)))[0], 200)

    # --- the room ---

    async def test_an_unknown_room_is_refused(self) -> None:
        self.refused(await self.send(self.body(room_id="!nowhere:x")))

    async def test_a_room_the_student_has_not_joined_is_refused(self) -> None:
        for membership in ("invite", "knock"):
            with self.subTest(membership=membership):
                self.rooms.facts_by_room[DM] = dm_facts(
                    present={STUDENT: membership, ADMIN: "join"}
                )
                self.refused(await self.send(self.body()))
        self.rooms.facts_by_room[DM] = dm_facts(present={ADMIN: "join"})
        self.refused(await self.send(self.body()))

    async def test_only_two_people_may_be_in_the_room(self) -> None:
        for membership in ("join", "invite", "knock"):
            with self.subTest(membership=membership):
                self.rooms.facts_by_room[DM] = dm_facts(
                    present={STUDENT: "join", ADMIN: "join", MATE: membership}
                )
                self.refused(await self.send(self.body()))
        # The other person must be there, not only invited or knocking.
        for membership in ("invite", "knock"):
            with self.subTest(other=membership):
                self.rooms.facts_by_room[DM] = dm_facts(
                    present={STUDENT: "join", ADMIN: membership}
                )
                self.refused(await self.send(self.body()))
        self.rooms.facts_by_room[DM] = dm_facts(present={STUDENT: "join"})
        self.refused(await self.send(self.body()))

    async def test_only_an_invite_only_room_qualifies(self) -> None:
        for rule in ("public", "knock", "restricted", "knock_restricted", None):
            with self.subTest(rule=rule):
                self.rooms.facts_by_room[DM] = dm_facts(join_rule=rule)
                self.refused(await self.send(self.body()))

    async def test_an_encrypted_room_is_refused(self) -> None:
        self.rooms.facts_by_room[DM] = dm_facts(encrypted=True)
        self.refused(await self.send(self.body()))

    async def test_a_space_is_refused(self) -> None:
        self.rooms.facts_by_room[DM] = dm_facts(is_space=True)
        self.refused(await self.send(self.body()))

    async def test_the_room_must_be_the_students_direct_chat_with_them(self) -> None:
        direct: Any
        for direct in (
            None,
            {},
            [DM],
            {ADMIN: []},
            {ADMIN: "!dm:x"},
            {ADMIN: ["!another:x"]},
            {MATE: [DM]},
        ):
            with self.subTest(direct=direct):
                self.rooms.direct_by_user[STUDENT] = direct
                self.refused(await self.send(self.body()))

    # --- the other person ---

    async def test_only_a_managing_courses_admin_or_support(self) -> None:
        # An admin of a course that does not manage the student; an admin of
        # a course the student is an admin of; a classmate; Pangea's bot.
        for other in (OTHER_ADMIN, MATE, "@someone:x", BOT):
            with self.subTest(other=other):
                self.rooms.facts_by_room[DM] = dm_facts(other)
                self.rooms.direct_by_user[STUDENT] = {other: [DM]}
                self.refused(await self.send(self.body()))

    async def test_the_team_may_be_in_the_support_chat(self) -> None:
        self.messages._support_chat = SupportChat(SUPPORT, TEAM)
        both = {STUDENT: "join", SUPPORT: "join"}
        self.rooms.direct_by_user[STUDENT] = {SUPPORT: [DM]}
        for team in ("invite", "join"):
            with self.subTest(team=team):
                self.sender.sent.clear()
                self._room({**both, TEAM: team})
                result = await self.send(self.body(txn_id=team))
                self.assertEqual(result, (200, {"event_id": "$sent"}))

    async def test_nobody_else_may_be_in_the_support_chat(self) -> None:
        self.messages._support_chat = SupportChat(SUPPORT, TEAM)
        both = {STUDENT: "join", SUPPORT: "join"}
        self.rooms.direct_by_user[STUDENT] = {
            other: [DM] for other in (SUPPORT, TEAM, ADMIN)
        }
        for present in (
            {**both, MATE: "join"},
            {**both, MATE: "invite"},
            {**both, ADMIN: "join"},
            {**both, TEAM: "join", MATE: "invite"},
            {**both, TEAM: "knock"},
            # Not the support chat: the team without Support, or not joined.
            {STUDENT: "join", TEAM: "join"},
            {STUDENT: "join", ADMIN: "join", TEAM: "join"},
            {STUDENT: "join", SUPPORT: "invite", TEAM: "join"},
        ):
            with self.subTest(present=present):
                self._room(present)
                self.refused(await self.send(self.body()))

    async def test_without_a_team_account_there_is_no_exception(self) -> None:
        self.rooms.direct_by_user[STUDENT] = {SUPPORT: [DM]}
        self._room({STUDENT: "join", SUPPORT: "join", TEAM: "join"})
        self.refused(await self.send(self.body()))

    def _room(self, present: Dict[str, str]) -> None:
        self.rooms.facts_by_room[DM] = dm_facts(present=present)

    def test_support_leaves_out_pangeas_bots(self) -> None:
        self.assertEqual(
            support_accounts([SUPPORT, BOT, "@bot-tutor:x", "@cms-bot:x"]),
            frozenset({SUPPORT}),
        )

    # --- failures and refusals ---

    async def test_a_failed_read_sends_nothing(self) -> None:
        self.rooms.fail = True
        with self.assertLogs(LOGGER, logging.WARNING) as logs:
            result = await self.send(self.body())
        self.assertEqual(result[0], 503)
        self.assertEqual(self.sender.sent, [])
        self.assertNoIds(logs.output)

    async def test_synapse_refusals_reach_the_student_unchanged(self) -> None:
        tier1 = SynapseError(
            403,
            "This message has been rejected as probable spam",
            Codes.FORBIDDEN,
            {"org.pangea.automated": True, "org.pangea.reason": "contact"},
        )
        self.sender.error = tier1
        result = await self.send(self.body())
        self.assertEqual(result, (403, tier1.error_dict(None)))
        self.assertIs(result[1]["org.pangea.automated"], True)
        self.sender.error = LimitExceededError("rc", retry_after_ms=500)
        status, payload = await self.send(self.body())
        self.assertEqual((status, payload["errcode"]), (429, Codes.LIMIT_EXCEEDED))

    async def test_a_shadow_banned_student_gets_a_made_up_event(self) -> None:
        self.sender.error = ShadowBanError()
        status, payload = await self.send(self.body())
        self.assertEqual(status, 200)
        self.assertTrue(payload["event_id"].startswith("$"))
        self.assertNotEqual(payload["event_id"], "$sent")

    async def test_a_failed_send_is_unavailable(self) -> None:
        self.sender.error = RuntimeError(f"lost {STUDENT} in {DM}")
        with self.assertLogs(LOGGER, logging.WARNING) as logs:
            result = await self.send(self.body())
        self.assertEqual(result[0], 503)
        self.assertNoIds(logs.output)

    async def test_logs_carry_no_ids_or_text(self) -> None:
        with self.assertLogs(LOGGER, logging.INFO) as logs:
            await self.send(self.body())
            self.rooms.facts_by_room[DM] = dm_facts(encrypted=True)
            await self.send(self.body())
        self.assertEqual(len(logs.output), 2)
        self.assertNoIds(logs.output)

    def assertNoIds(self, lines: List[str]) -> None:
        for line in lines:
            for secret in (STUDENT, ADMIN, DM, "Can you help?", "database down"):
                self.assertNotIn(secret, line)
            self.assertNotIn("lost", line)


def state_event(content: Dict[str, Any]) -> Any:
    return SimpleNamespace(content=content)


def dm_state(members: Dict[str, str], rule: str = "invite") -> Dict[Any, Any]:
    state: Dict[Any, Any] = {
        ("m.room.create", ""): state_event({}),
        ("m.room.join_rules", ""): state_event({"join_rule": rule}),
    }
    for user, membership in members.items():
        state[("m.room.member", user)] = state_event({"membership": membership})
    return state


def message(
    room: str = DM, sender: str = STUDENT, device: Any = "DEVICE", txn: Any = "t1"
) -> Any:
    return SimpleNamespace(
        type="m.room.message",
        room_id=room,
        sender=sender,
        internal_metadata=SimpleNamespace(device_id=device, txn_id=txn),
    )


class AuthorisingSender(Sender):
    """Synapse's send: runs the module's ``check_event_allowed`` against the
    room's state at that moment, and refuses as Synapse does on False."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: Optional[SuspendedMessages] = None
        self.state_at_send: Dict[Any, Any] = dm_state({STUDENT: "join", ADMIN: "join"})

    async def send(
        self, requester: Requester, room_id: str, body: str, txn_id: str
    ) -> str:
        assert self.messages is not None
        allowed, _ = await self.messages.check_event_allowed(
            message(room_id, requester.user.to_string(), requester.device_id, txn_id),
            self.state_at_send,
        )
        if not allowed:
            raise SynapseError(403, "This event is not allowed", Codes.FORBIDDEN)
        return await super().send(requester, room_id, body, txn_id)


class TestRoomRecheckedAtSend(TestSuspendedMessage):
    """The room's shape again, against the state Synapse authorises the send
    with: what changed after the first check refuses it."""

    def setUp(self) -> None:
        super().setUp()
        self.sender = AuthorisingSender()
        self.messages = SuspendedMessages(
            is_suspended=self._is_suspended,
            managing=self._managing,
            is_course_admin=self._is_course_admin,
            support=support_accounts([SUPPORT]),
            rooms=self.rooms,
            sender=self.sender,
        )
        self.sender.messages = self.messages

    async def test_support_is_reachable_without_any_managing_course(self) -> None:
        self.sender.state_at_send = dm_state({STUDENT: "join", SUPPORT: "join"})
        await super().test_support_is_reachable_without_any_managing_course()

    def _room(self, present: Dict[str, str]) -> None:
        super()._room(present)
        self.sender.state_at_send = dm_state(present)

    async def test_the_team_may_arrive_in_the_support_chat_before_the_send(
        self,
    ) -> None:
        self.messages._support_chat = SupportChat(SUPPORT, TEAM)
        both = {STUDENT: "join", SUPPORT: "join"}
        self.rooms.direct_by_user[STUDENT] = {SUPPORT: [DM]}
        self.rooms.facts_by_room[DM] = dm_facts(present=both)
        self.sender.state_at_send = dm_state({**both, TEAM: "invite"})
        self.assertEqual((await self.send(self.body()))[0], 200)
        self.sender.sent.clear()
        self.sender.state_at_send = dm_state({**both, TEAM: "join", MATE: "invite"})
        self.refused(await self.send(self.body(txn_id="t2")))

    async def test_a_room_unchanged_at_send_is_sent(self) -> None:
        self.assertEqual(await self.send(self.body()), (200, {"event_id": "$sent"}))

    async def test_someone_arriving_before_the_send_refuses_it(self) -> None:
        for membership in ("join", "invite", "knock"):
            with self.subTest(membership=membership):
                self.sender.state_at_send = dm_state(
                    {STUDENT: "join", ADMIN: "join", MATE: membership}
                )
                self.refused(await self.send(self.body(txn_id=membership)))

    async def test_a_room_otherwise_changed_before_the_send_refuses_it(self) -> None:
        for state in (
            dm_state({STUDENT: "join", MATE: "join"}),
            dm_state({STUDENT: "join", ADMIN: "leave"}),
            dm_state({STUDENT: "join", ADMIN: "join"}, rule="public"),
            {
                **dm_state({STUDENT: "join", ADMIN: "join"}),
                ("m.room.encryption", ""): state_event({}),
            },
        ):
            with self.subTest(state=state):
                self.sender.state_at_send = state
                self.refused(await self.send(self.body()))

    async def test_other_events_are_left_alone(self) -> None:
        crowded = dm_state({STUDENT: "join", ADMIN: "join", MATE: "join"})
        # Nothing in flight; then in flight, but another event, sender,
        # device or transaction.
        self.assertEqual(
            await self.messages.check_event_allowed(message(), crowded), (True, None)
        )
        self.messages._in_flight[(DM, STUDENT, "DEVICE", "t1")] = Flight(ADMIN)
        for event in (
            message(sender=ADMIN),
            message(device="OTHER"),
            message(txn="t2"),
            message(device=None),
            message(room="!other:x"),
            SimpleNamespace(**{**vars(message()), "type": "m.reaction"}),
        ):
            with self.subTest(event=event):
                self.assertEqual(
                    await self.messages.check_event_allowed(event, crowded),
                    (True, None),
                )

    async def test_the_same_send_twice_at_once_waits_for_the_first(self) -> None:
        self.messages._in_flight[(DM, STUDENT, "DEVICE", "t1")] = Flight(ADMIN)
        self.assertEqual((await self.send(self.body()))[0], 503)
        self.assertEqual(self.sender.sent, [])

    async def test_the_flight_ends_with_the_send(self) -> None:
        await self.send(self.body())
        self.sender.error = RuntimeError("down")
        with self.assertLogs(LOGGER, logging.WARNING):
            await self.send(self.body(txn_id="t2"))
        self.assertEqual(self.messages._in_flight, {})

    async def test_reads_synapses_own_event_metadata(self) -> None:
        """The device and transaction are read off Synapse's real metadata,
        as event creation sets them, so the re-check is never skipped."""
        metadata = EventInternalMetadata({})
        metadata.device_id = "DEVICE"
        metadata.txn_id = "t1"
        event = SimpleNamespace(**{**vars(message()), "internal_metadata": metadata})
        self.messages._in_flight[(DM, STUDENT, "DEVICE", "t1")] = Flight(ADMIN)
        crowded = dm_state({STUDENT: "join", ADMIN: "join", MATE: "join"})
        self.assertEqual(
            await self.messages.check_event_allowed(event, crowded), (False, None)
        )
        # Unset, as on an event no client sent: left alone.
        bare = SimpleNamespace(
            **{**vars(message()), "internal_metadata": EventInternalMetadata({})}
        )
        self.assertEqual(
            await self.messages.check_event_allowed(bare, crowded), (True, None)
        )
