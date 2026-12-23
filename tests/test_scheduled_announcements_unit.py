"""Scheduled announcements: the row's states, what a crash leaves, and each
route's rules, over the real store on an in-memory database. Synapse's own
send, sign-in, power levels and account deletion are covered on a real server
in ``test_scheduled_announcements_e2e.py``."""

from __future__ import annotations

import unittest
from typing import Any, Dict, List, Optional, Set, Tuple
from unittest.mock import MagicMock, patch

from synapse.api.errors import AuthError, SynapseError

from synapse_pangea_chat.scheduled_announcements.api import (
    MAX_MESSAGES,
    MAX_MESSAGES_BYTES,
    MAX_WAITING,
    ScheduledAnnouncementHandlers,
)
from synapse_pangea_chat.scheduled_announcements.sender import (
    LATE_MS,
    STUCK_MS,
    AnnouncementSender,
)
from synapse_pangea_chat.scheduled_announcements.store import (
    ScheduledAnnouncementStore,
)
from synapse_pangea_chat.student_invitations import report
from tests.test_seat_invitations_unit import (
    OTHER_ROOM,
    ROOM,
    STUDENT,
    TEACHER,
    FakeAdmins,
    RollbackPool,
)

CO_TEACHER = "@coteacher:x"
OTHER_TEACHER = "@otherteacher:x"
CHAT = "!announcements:x"
OTHER_CHAT = "!introductions:x"
MINUTE_MS = 60 * 1000
DAY_MS = 24 * 60 * MINUTE_MS
TEXT = {"msgtype": "m.text", "body": "No class on Friday"}
IMAGE = {"msgtype": "m.image", "body": "map.png", "url": "mxc://x/map"}
FILE = {"msgtype": "m.file", "body": "homework.pdf", "url": "mxc://x/homework"}


class FakeApi:
    """The chat server's send: what was posted, and a failure to raise at the
    n-th message from now."""

    def __init__(self) -> None:
        self.posted: List[Tuple[str, str, str]] = []
        self.fail: Dict[int, BaseException] = {}
        self.attempts = 0
        self.during: Any = None

    async def create_and_send_event_into_room(self, event: Dict[str, Any]) -> None:
        self.attempts += 1
        if self.during is not None:
            await self.during()
        error = self.fail.get(self.attempts)
        if error is not None:
            raise error
        assert event["type"] == "m.room.message"
        self.posted.append(
            (event["room_id"], event["sender"], event["content"]["body"])
        )


class FakeChats:
    def __init__(self) -> None:
        self.chats: Set[Tuple[str, str]] = {(ROOM, CHAT)}
        self.error: Optional[Exception] = None

    async def is_announcements_chat(self, course: str, chat: str) -> bool:
        if self.error is not None:
            raise self.error
        return (course, chat) in self.chats


class FakeRooms:
    def __init__(self) -> None:
        self.joined: Set[Tuple[str, str]] = {(CHAT, TEACHER), (CHAT, CO_TEACHER)}

    async def membership(self, room_id: str, user_id: str) -> Optional[str]:
        return "join" if (room_id, user_id) in self.joined else None

    async def course_name(self, room_id: str) -> Optional[str]:
        raise AssertionError("not read here")

    async def access_code(self, room_id: str) -> Optional[str]:
        raise AssertionError("not read here")


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        homeserver = MagicMock()
        homeserver.get_datastores.return_value.main.db_pool = RollbackPool()
        self.store = ScheduledAnnouncementStore(homeserver)
        self.api = FakeApi()
        self.admins = FakeAdmins()
        self.admins.admins = {
            (ROOM, TEACHER),
            (ROOM, CO_TEACHER),
            (OTHER_ROOM, OTHER_TEACHER),
        }
        self.chats = FakeChats()
        self.rooms = FakeRooms()
        self.now = 1_800_000_000_000
        self.sender = self.new_sender()
        self.routes = ScheduledAnnouncementHandlers(
            self.store,
            self.admins,
            self.rooms,
            self.chats,
            self.sender,
            now=lambda: self.now,
        )

    def new_sender(self) -> AnnouncementSender:
        return AnnouncementSender(
            self.api, self.store, self.admins, self.chats, now=lambda: self.now
        )

    async def add(
        self, *messages: Dict[str, Any], in_ms: int = DAY_MS, writer: str = TEACHER
    ) -> Dict[str, Any]:
        status, row = await self.routes.add(
            writer, self.new(messages=list(messages) or [TEXT], in_ms=in_ms)
        )
        self.assertEqual(status, 200, row)
        return row

    def new(self, in_ms: int = DAY_MS, **changes: Any) -> Dict[str, Any]:
        return {
            "room_id": ROOM,
            "chat_room_id": CHAT,
            "messages": [TEXT],
            "send_at_ms": self.now + in_ms,
            **changes,
        }

    @staticmethod
    def on(row: Dict[str, Any], **more: Any) -> Dict[str, Any]:
        """The body of an action on ``row`` as the caller sees it."""
        return {"room_id": ROOM, "id": row["id"], "version": row["version"], **more}

    async def row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        now = await self.store.get(row["id"])
        assert now is not None
        return now

    async def expect(
        self, row: Dict[str, Any], state: str, reason: Optional[str] = None
    ) -> Dict[str, Any]:
        now = await self.row(row)
        self.assertEqual((now["state"], now["reason"]), (state, reason))
        return now

    def refused(self, answer: Tuple[int, Dict[str, Any]], status: int, code: str):
        self.assertEqual((answer[0], answer[1].get("errcode")), (status, code))


class TestSending(_Base):
    async def test_it_goes_out_once_at_its_time_in_order_as_its_writer(self):
        row = await self.add(TEXT, IMAGE, FILE)
        self.now += DAY_MS - 1
        await self.sender.run_due()
        self.assertEqual(self.api.posted, [])

        self.now += 1
        await self.sender.run_due()
        await self.sender.run_due()
        self.assertEqual(
            self.api.posted,
            [(CHAT, TEACHER, message["body"]) for message in (TEXT, IMAGE, FILE)],
        )
        self.assertIsNone(await self.store.get(row["id"]))

    async def test_every_due_row_goes_in_one_look_oldest_first(self):
        for n in range(MAX_WAITING):
            message = {**TEXT, "body": str(n)}
            await self.add(message, in_ms=DAY_MS - n * MINUTE_MS)
        self.now += DAY_MS
        await self.sender.run_due()
        self.assertEqual(
            [body for _, _, body in self.api.posted],
            [str(n) for n in reversed(range(MAX_WAITING))],
        )

    async def test_over_an_hour_late_is_not_sent_and_an_hour_still_goes(self):
        late = await self.add({**TEXT, "body": "late"}, in_ms=1)
        await self.add({**TEXT, "body": "in time"}, in_ms=2)
        self.now += 2 + LATE_MS
        await self.sender.run_due()
        await self.expect(late, "not_sent", "late")
        self.assertEqual([body for _, _, body in self.api.posted], ["in time"])

    async def test_waiting_its_turn_never_makes_a_row_late(self):
        await self.add({**TEXT, "body": "slow"}, in_ms=1)
        await self.add({**TEXT, "body": "behind it"}, in_ms=1)
        self.now += 1

        async def slowly() -> None:
            self.now += 2 * LATE_MS

        self.api.during = slowly
        await self.sender.run_due()
        self.assertEqual(
            sorted(body for _, _, body in self.api.posted), ["behind it", "slow"]
        )

    async def test_a_writer_no_longer_an_admin_or_a_changed_chat_is_not_sent(self):
        row = await self.add(in_ms=1)
        self.admins.admins.remove((ROOM, TEACHER))
        self.now += 1
        await self.sender.run_due()
        await self.expect(row, "not_sent", "not_admin")

        self.admins.admins.add((ROOM, TEACHER))
        row = await self.add(in_ms=1)
        self.chats.chats.clear()
        self.now += 1
        await self.sender.run_due()
        await self.expect(row, "not_sent", "chat_changed")
        self.assertEqual(self.api.posted, [])

    async def test_a_failed_check_leaves_the_row_waiting_and_the_others_go(self):
        stuck = await self.add(in_ms=1)
        await self.add({**TEXT, "body": "other"}, in_ms=2, writer=CO_TEACHER)
        working = self.admins.is_course_admin

        async def failing(room_id: str, user_id: str) -> bool:
            if user_id == TEACHER:
                raise RuntimeError("database gone")
            return await working(room_id, user_id)

        self.now += 2
        with patch.object(self.admins, "is_course_admin", failing):
            await self.sender.run_due()
        self.assertEqual([body for _, _, body in self.api.posted], ["other"])
        self.assertEqual((await self.expect(stuck, "waiting"))["version"], 1)

        await self.sender.run_due()
        self.assertEqual(len(self.api.posted), 2)

    async def test_only_an_outright_refusal_of_the_first_message_is_not_sent(self):
        refusal = AuthError(403, "no")
        for error, at, state, reason in (
            (refusal, 1, "not_sent", "refused"),
            (refusal, 2, "check", None),
            (SynapseError(502, "gone"), 1, "check", None),
            (TimeoutError(), 1, "check", None),
        ):
            with self.subTest(error=type(error).__name__, at=at):
                row = await self.add(TEXT, FILE, in_ms=1)
                self.api.attempts = 0
                self.api.fail = {at: error}
                self.now += 1
                await self.sender.run_due()
                await self.expect(row, state, reason)

                # Never again: not by the clock, not by hand.
                self.api.fail = {}
                before = list(self.api.posted)
                self.now += MINUTE_MS
                await self.sender.run_due()
                body = self.on(await self.row(row))
                self.refused(
                    await self.routes.send(TEACHER, body), 409, "ORG.PANGEA.CHANGED"
                )
                self.assertEqual(self.api.posted, before)


class TestNeverTwice(_Base):
    async def test_a_server_that_stops_mid_send_never_sends_again(self):
        """The post never returns and never fails, as when the process dies."""

        class Died(BaseException):
            pass

        row = await self.add(TEXT, FILE, in_ms=1)
        self.now += 1
        self.api.fail = {2: Died()}
        with self.assertRaises(Died):
            await self.sender.run_due()
        await self.expect(row, "sending")
        posted = list(self.api.posted)

        # The server is back: the row is left alone, then asks to be checked.
        restarted = self.new_sender()
        self.now += STUCK_MS
        await restarted.run_due()
        await self.expect(row, "sending")
        self.now += 1
        await restarted.run_due()
        await self.expect(row, "check")
        await restarted.run_due()
        self.assertEqual(self.api.posted, posted)

    async def test_a_sent_row_that_could_not_be_deleted_is_not_sent_again(self):
        row = await self.add(in_ms=1)
        self.now += 1
        with patch.object(self.store, "delete_sent", side_effect=RuntimeError):
            await self.sender.run_due()
        self.now += STUCK_MS + 1
        await self.sender.run_due()
        await self.expect(row, "check")
        self.assertEqual(len(self.api.posted), 1)

    async def test_send_now_and_the_clock_never_both_send(self):
        row = await self.add(in_ms=1)
        self.now += 1
        answers: List[Tuple[int, Dict[str, Any]]] = []
        working = self.chats.is_announcements_chat

        async def sent_meanwhile(course: str, chat: str) -> bool:
            # The clock has read the row; a teacher sends it before it claims.
            if not answers:
                answers.append((0, {}))
                answers.append(await self.routes.send(CO_TEACHER, self.on(row)))
            return await working(course, chat)

        with patch.object(self.chats, "is_announcements_chat", sent_meanwhile):
            await self.sender.run_due()
        self.assertEqual(answers[1], (200, {"outcome": "sent"}))
        self.assertEqual(self.api.posted, [(CHAT, TEACHER, TEXT["body"])])

    async def test_a_look_never_starts_while_one_is_running(self):
        await self.add(TEXT, FILE, in_ms=1)
        await self.add(TEXT, FILE, in_ms=1)
        self.now += 1
        self.api.during = self.sender.run_due
        await self.sender.run_due()
        self.assertEqual(
            [body for _, _, body in self.api.posted],
            [TEXT["body"], FILE["body"]] * 2,
        )


class TestAccountDeleted(_Base):
    async def test_the_words_files_and_name_go_from_that_writers_rows_only(self):
        gone = await self.add(TEXT, FILE)
        kept = await self.add(writer=CO_TEACHER)
        self.assertEqual(await self.store.strip_writer(TEACHER), 1)
        row = await self.expect(gone, "not_sent", "writer_gone")
        self.assertEqual((row["writer"], row["messages"]), (None, []))
        self.assertEqual(row["version"], 2)
        await self.expect(kept, "waiting")

        # What is left can only be deleted.
        self.refused(
            await self.routes.change(
                CO_TEACHER, self.on(row, send_at_ms=self.now + DAY_MS)
            ),
            409,
            "ORG.PANGEA.CHANGED",
        )
        self.assertEqual(await self.routes.delete(CO_TEACHER, self.on(row)), (200, {}))


class TestRoutes(_Base):
    async def test_only_this_courses_admins_and_one_answer_for_everyone_else(self):
        row = await self.add()
        time = self.now + 2 * DAY_MS
        for caller in ("@stranger:x", STUDENT, OTHER_TEACHER):
            for call, args in (
                (self.routes.list, {"room_id": ROOM}),
                (self.routes.add, self.new()),
                (self.routes.change, self.on(row, send_at_ms=time)),
                (self.routes.send, self.on(row)),
                (self.routes.delete, self.on(row)),
                (self.routes.delete, {**self.on(row), "id": "missing"}),
                (self.routes.list, {"room_id": "!missing:x"}),
            ):
                answer = await call(caller, args)
                self.assertEqual(
                    answer,
                    (
                        403,
                        {
                            "error": "Forbidden: course admin required",
                            "errcode": "M_FORBIDDEN",
                        },
                    ),
                )
        # An admin of another course cannot reach the row through their own.
        body = {**self.on(row), "room_id": OTHER_ROOM}
        for call in (self.routes.send, self.routes.delete):
            self.refused(await call(OTHER_TEACHER, body), 404, "M_NOT_FOUND")
        self.refused(
            await self.routes.change(OTHER_TEACHER, {**body, "send_at_ms": time}),
            404,
            "M_NOT_FOUND",
        )
        await self.expect(row, "waiting")
        self.assertEqual(self.api.posted, [])

    async def test_another_admin_moves_sends_and_deletes_but_only_the_writer_edits(
        self,
    ):
        row = await self.add()
        self.refused(
            await self.routes.change(CO_TEACHER, self.on(row, messages=[FILE])),
            403,
            "ORG.PANGEA.NOT_WRITER",
        )
        time = self.now + 2 * DAY_MS
        status, moved = await self.routes.change(
            CO_TEACHER, self.on(row, send_at_ms=time)
        )
        self.assertEqual((status, moved["send_at_ms"]), (200, time))
        self.assertEqual((moved["version"], moved["writer"]), (2, TEACHER))
        status, edited = await self.routes.change(
            TEACHER, self.on(moved, messages=[TEXT, FILE])
        )
        self.assertEqual((status, edited["version"]), (200, 3))
        self.assertEqual(edited["messages"], [TEXT, FILE])
        self.assertEqual(
            await self.routes.send(CO_TEACHER, self.on(edited)),
            (200, {"outcome": "sent"}),
        )
        self.assertEqual({sender for _, sender, _ in self.api.posted}, {TEACHER})
        again = await self.add()
        self.assertEqual(
            await self.routes.delete(CO_TEACHER, self.on(again)), (200, {})
        )
        self.assertEqual(
            await self.routes.list(TEACHER, {"room_id": ROOM}),
            (200, {"announcements": []}),
        )

    async def test_an_action_on_what_someone_else_changed_first_is_refused(self):
        seen = await self.add()
        time = self.now + 2 * DAY_MS
        await self.routes.change(CO_TEACHER, self.on(seen, send_at_ms=time))
        for call, more in (
            (self.routes.change, {"send_at_ms": time}),
            (self.routes.change, {"messages": [FILE]}),
            (self.routes.send, {}),
            (self.routes.delete, {}),
        ):
            self.refused(
                await call(TEACHER, self.on(seen, **more)), 409, "ORG.PANGEA.CHANGED"
            )
        self.assertEqual((await self.expect(seen, "waiting"))["send_at_ms"], time)

    async def test_nothing_touches_one_being_sent(self):
        row = await self.row(await self.add())
        sending = await self.store.change(row, state="sending", claimed_at_ms=self.now)
        assert sending is not None
        for call, more in (
            (self.routes.change, {"send_at_ms": self.now + 1}),
            (self.routes.change, {"messages": [FILE]}),
            (self.routes.send, {}),
            (self.routes.delete, {}),
        ):
            self.refused(
                await call(TEACHER, self.on(sending, **more)),
                409,
                "ORG.PANGEA.CHANGED",
            )

    async def test_a_late_one_can_be_edited_moved_or_sent_now(self):
        first, second = await self.add(in_ms=1), await self.add(in_ms=1)
        self.now += LATE_MS + 2
        await self.sender.run_due()
        first, second = await self.row(first), await self.row(second)
        _, first = await self.routes.change(TEACHER, self.on(first, messages=[FILE]))
        self.assertEqual((first["state"], first["reason"]), ("not_sent", "late"))
        _, first = await self.routes.change(
            TEACHER, self.on(first, send_at_ms=self.now + DAY_MS)
        )
        self.assertEqual((first["state"], first["reason"]), ("waiting", None))
        self.assertEqual(
            await self.routes.send(TEACHER, self.on(second)),
            (200, {"outcome": "sent"}),
        )

    async def test_send_now_answers_with_the_row_it_kept(self):
        row = await self.add()
        self.api.fail = {1: AuthError(403, "no")}
        status, body = await self.routes.send(TEACHER, self.on(row))
        self.assertEqual((status, body["outcome"]), (200, "kept"))
        kept = body["announcement"]
        self.assertEqual((kept["state"], kept["reason"]), ("not_sent", "refused"))
        self.assertEqual(kept["version"], (await self.row(row))["version"])
        self.assertEqual(await self.routes.delete(TEACHER, self.on(kept)), (200, {}))

    async def test_a_new_one_is_kept_only_if_it_could_be_sent_now(self):
        big = {**TEXT, "body": "x" * MAX_MESSAGES_BYTES}
        bad = (400, "M_INVALID_PARAM")
        for changes, (status, code) in (
            ({"chat_room_id": OTHER_CHAT}, (409, "ORG.PANGEA.NOT_ANNOUNCEMENTS_CHAT")),
            ({"in_ms": 0}, (400, "ORG.PANGEA.INVALID_SEND_AT")),
            ({"in_ms": 366 * DAY_MS + 1}, (400, "ORG.PANGEA.INVALID_SEND_AT")),
            ({"send_at_ms": "soon"}, (400, "ORG.PANGEA.INVALID_SEND_AT")),
            ({"messages": []}, bad),
            ({"messages": [TEXT] * (MAX_MESSAGES + 1)}, bad),
            ({"messages": [big]}, bad),
            ({"messages": [{"msgtype": "m.notice", "body": "hi"}]}, bad),
            ({"messages": [{"msgtype": "m.text"}]}, bad),
            ({"messages": [{**IMAGE, "info": {"w": 1.5}}]}, bad),
            ({"messages": [{**TEXT, "body": "\ud800"}]}, bad),
        ):
            with self.subTest(changes=str(changes)[:60]):
                self.refused(
                    await self.routes.add(TEACHER, self.new(**changes)), status, code
                )
        self.rooms.joined.remove((CHAT, TEACHER))
        self.refused(
            await self.routes.add(TEACHER, self.new()), 409, "ORG.PANGEA.NOT_IN_CHAT"
        )
        self.assertEqual(await self.store.in_course(ROOM), [])
        self.rooms.joined.add((CHAT, TEACHER))
        await self.add(*[TEXT] * MAX_MESSAGES, in_ms=366 * DAY_MS)

    async def test_a_course_has_at_most_fifty_waiting(self):
        late = await self.add(in_ms=1)
        self.now += LATE_MS + 2
        await self.sender.run_due()
        late = await self.expect(late, "not_sent", "late")
        rows = [await self.add() for _ in range(MAX_WAITING)]
        time = self.now + 2 * DAY_MS
        full = (409, "ORG.PANGEA.TOO_MANY_WAITING")
        self.refused(await self.routes.add(TEACHER, self.new()), *full)
        self.refused(
            await self.routes.change(TEACHER, self.on(late, send_at_ms=time)), *full
        )
        # Moving one that already waits is not one more.
        status, _ = await self.routes.change(TEACHER, self.on(rows[0], send_at_ms=time))
        self.assertEqual(status, 200)


class TestReports(_Base):
    async def test_a_failure_is_reported_without_the_message(self):
        words = {**TEXT, "body": "Ana is absent"}
        row = await self.add(words, in_ms=1)
        self.api.fail = {1: AuthError(403, "Ana is absent")}
        self.now += 1
        with (
            patch.object(report, "sentry_sdk") as sentry,
            self.assertLogs("synapse.module.synapse_pangea_chat", "DEBUG") as logs,
        ):
            await self.sender.run_due()
        sentry.capture_message.assert_called_once()
        said = "\n".join(logs.output) + str(sentry.mock_calls)
        self.assertIn(row["id"], said)
        self.assertNotIn("absent", said)
