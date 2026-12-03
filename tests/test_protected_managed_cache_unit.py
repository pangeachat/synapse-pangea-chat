"""Who a Protected course manages, cached per user on each process and dropped
only when something changes it (pangeachat/.github#799): every write to a
managed record, inside that write's own transaction and on every process, and
a change to a course's ``pangea.course_management`` event. Nothing re-reads it
on a timer.

Over the real store on an in-memory database; Synapse's surfaces are doubles.
"""

from __future__ import annotations

import itertools
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from synapse_pangea_chat.student_invitations.controls import (
    Controls,
    check_invalidation_stream,
)
from synapse_pangea_chat.student_invitations.protected import COURSE_MANAGEMENT
from synapse_pangea_chat.student_invitations.store import (
    CLAIMED,
    StudentInvitationStore,
)
from tests.test_seat_invitations_unit import OTHER_ROOM, ROOM, STUDENT, TEACHER
from tests.test_seat_invitations_unit import FakeMain as _SeatMain

CHAT_COURSES = "synapse_pangea_chat.student_invitations.controls.ChatCourses"
CACHE = "synapse_pangea_chat.student_invitations.controls.managed_lookup"
PROTECTED = {"protected": True}


class _Main(_SeatMain):
    """The store's database, plus the cache stream other processes read."""

    def __init__(self) -> None:
        super().__init__()
        self.streamed: List[Tuple[str, Tuple[Any, ...]]] = []
        self.members: List[str] = []
        self.members_error: Optional[Exception] = None

    def _send_invalidation_to_replication(
        self, txn: Any, cache_name: str, keys: Tuple[Any, ...]
    ) -> None:
        self.streamed.append((cache_name, tuple(keys)))

    async def get_users_in_room(self, room_id: str) -> List[str]:
        if self.members_error is not None:
            raise self.members_error
        return self.members


class _Api:
    def __init__(self, main: _Main) -> None:
        self.server_name = "x"
        self.contents: Dict[str, Dict[str, Any]] = {ROOM: dict(PROTECTED)}
        self.state_reads = 0
        self.registered: Dict[str, Any] = {}
        self.cached: List[Any] = []
        self.loops: List[Any] = []
        self._hs = SimpleNamespace(
            hostname="x",
            get_datastores=lambda: SimpleNamespace(main=main),
            get_clock=lambda: SimpleNamespace(time=lambda: 0.0),
            get_storage_controllers=lambda: None,
        )

    async def get_room_state(self, room_id: str, keys: Any) -> Dict[Any, Any]:
        self.state_reads += 1
        content = self.contents.get(room_id)
        if content is None:
            return {}
        return {(COURSE_MANAGEMENT, ""): SimpleNamespace(content=content)}

    def register_spam_checker_callbacks(self, **callbacks: Any) -> None:
        self.registered.update(callbacks)

    def register_third_party_rules_callbacks(self, **callbacks: Any) -> None:
        self.registered.update(callbacks)

    def register_cached_function(self, func: Any) -> None:
        self.cached.append(func)

    def looping_background_call(self, f: Any, msec: float, *a: Any, **k: Any) -> None:
        self.loops.append(f)


def management_event(room_id: str = ROOM) -> Any:
    return SimpleNamespace(
        type=COURSE_MANAGEMENT,
        state_key="",
        room_id=room_id,
        content=dict(PROTECTED),
    )


class ManagedCacheTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.main = _Main()
        self.store = StudentInvitationStore(
            SimpleNamespace(get_datastores=lambda: SimpleNamespace(main=self.main))
        )
        self.api = _Api(self.main)
        with patch(CHAT_COURSES):
            self.controls = Controls(self.api, self.store, None, None, ())
        self._ids = itertools.count()

    async def managed(self) -> bool:
        return bool(await self.controls.is_managed(STUDENT))

    async def start(self, room_id: str = ROOM) -> None:
        await self.store.start_managed(
            room_id, STUDENT, actor=TEACHER, via=None, joined_at_ms=None, now_ms=1
        )

    async def claim(self, *, managed: bool) -> str:
        rows = await self.store.add(
            ROOM,
            [("s@school.example", "s@school.example")],
            "manual",
            TEACHER,
            1,
            lambda: f"inv{next(self._ids)}",
        )
        outcome, _ = await self.store.claim_txn(
            rows[0]["id"],
            STUDENT,
            email_match=True,
            grant=False,
            now_ms=2,
            managed=managed,
        )
        self.assertEqual(outcome, CLAIMED)
        return str(rows[0]["id"])

    def assert_streamed(self) -> None:
        """The write told every other process, in its own transaction."""
        self.assertIn((CACHE, (STUDENT,)), self.main.streamed)
        self.main.streamed.clear()

    # --- no timer ---

    async def test_nothing_re_reads_who_is_managed_on_a_timer(self) -> None:
        self.controls.register()
        self.assertEqual(self.api.loops, [])
        self.assertEqual(self.api.cached, [self.controls.managed_lookup])
        self.assertIn("on_new_event", self.api.registered)

    async def test_startup_fails_loudly_without_the_invalidation_stream(self) -> None:
        # A Synapse upgrade that drops or changes the private method stops
        # the server, rather than leaving other processes' caches stale.
        check_invalidation_stream(self.main)

        class Renamed:
            pass

        class Changed:
            def _send_invalidation_to_replication(self, txn: Any, keys: Any) -> None:
                pass

        for main, problem in ((Renamed(), "is missing"), (Changed(), "takes")):
            with self.assertRaises(RuntimeError) as raised:
                check_invalidation_stream(main)
            message = str(raised.exception)
            self.assertIn("_send_invalidation_to_replication", message)
            self.assertIn(problem, message)
            self.assertIn("1.159.0", message)
        self.controls._main = Renamed()
        with self.assertRaises(RuntimeError):
            self.controls.register()
        self.assertEqual(self.api.registered, {})

    async def test_a_lookup_is_read_once_until_something_changes(self) -> None:
        await self.start()
        self.assertTrue(await self.managed())
        reads = self.api.state_reads
        for _ in range(3):
            self.assertTrue(await self.managed())
        self.assertEqual(self.api.state_reads, reads)

    # --- every write to a managed record ---

    async def test_management_starting_reaches_the_cache(self) -> None:
        self.assertFalse(await self.managed())
        await self.start()
        self.assert_streamed()
        self.assertTrue(await self.managed())

    async def test_a_claim_reaches_the_cache(self) -> None:
        self.assertFalse(await self.managed())
        await self.claim(managed=True)
        self.assert_streamed()
        self.assertTrue(await self.managed())

    async def test_a_repaired_claim_reaches_the_cache(self) -> None:
        invitation = await self.claim(managed=False)
        self.assertFalse(await self.managed())
        self.assertEqual(
            await self.store.set_managed(invitation, STUDENT, 3), "inserted"
        )
        self.assert_streamed()
        self.assertTrue(await self.managed())

    async def test_asking_and_each_answer_reach_the_cache(self) -> None:
        await self.start()
        self.assertTrue(await self.managed())
        self.assertEqual(
            await self.store.ask(ROOM, [(STUDENT, "unknown", None)], TEACHER, 5, 5),
            [STUDENT],
        )
        self.assert_streamed()
        self.assertFalse(await self.managed())
        await self.store.answer(ROOM, STUDENT, accept=True, actor=STUDENT, now_ms=6)
        self.assert_streamed()
        self.assertTrue(await self.managed())
        await self.store.ask(ROOM, [(STUDENT, "unknown", None)], TEACHER, 7, 7)
        self.assertFalse(await self.managed())
        await self.store.answer(ROOM, STUDENT, accept=False, actor=STUDENT, now_ms=8)
        self.assert_streamed()
        self.assertFalse(await self.managed())

    async def test_graduation_reaches_the_cache(self) -> None:
        await self.start()
        self.assertTrue(await self.managed())
        self.assertEqual(await self.store.graduate(ROOM, None, TEACHER, 9), [STUDENT])
        self.assert_streamed()
        self.assertFalse(await self.managed())

    async def test_a_support_move_reaches_the_cache(self) -> None:
        # OTHER_ROOM is not Protected: moved there, the student is not managed.
        await self.start()
        self.assertTrue(await self.managed())
        self.assertTrue(
            await self.store.move_managed(STUDENT, ROOM, OTHER_ROOM, TEACHER, 10)
        )
        self.assert_streamed()
        self.assertFalse(await self.managed())
        self.assertTrue(
            await self.store.move_managed(STUDENT, OTHER_ROOM, ROOM, TEACHER, 11)
        )
        self.assert_streamed()
        self.assertTrue(await self.managed())

    async def test_a_failed_write_drops_nothing_here(self) -> None:
        # Dropped once the write commits: a write that fails changes nothing.
        self.assertFalse(await self.managed())
        self.main.db_pool.error = RuntimeError("down")
        with self.assertRaises(RuntimeError):
            await self.start()
        self.main.db_pool.error = None
        reads = self.api.state_reads
        self.assertFalse(await self.managed())
        self.assertEqual(self.api.state_reads, reads)

    # --- a course turned Protected or not ---

    async def test_a_course_turning_protected_flips_enforcement_at_once(self) -> None:
        self.api.contents = {ROOM: {}}
        await self.start()
        self.assertFalse(await self.managed())
        self.api.contents = {ROOM: dict(PROTECTED)}
        await self.controls.on_new_event(management_event(), {})
        self.assertTrue(await self.managed())
        self.api.contents = {ROOM: {}}
        await self.controls.on_new_event(management_event(), {})
        self.assertFalse(await self.managed())

    async def test_any_other_event_keeps_the_cache(self) -> None:
        await self.start()
        self.assertTrue(await self.managed())
        reads = self.api.state_reads
        message = SimpleNamespace(type="m.room.message", room_id=ROOM)
        await self.controls.on_new_event(message, {})
        self.assertTrue(await self.managed())
        self.assertEqual(self.api.state_reads, reads)

    # --- who is party to an action ---

    async def test_a_managed_sender_is_known_without_reading_the_room(self) -> None:
        # Fail closed: once the sender is known to be managed, a failed read
        # of the room's members cannot turn the action into one no managed
        # user is party to.
        await self.start()
        self.main.members_error = RuntimeError("down")
        self.assertTrue(await self.controls._in_small_room(STUDENT, "!dm:x"))
        with self.assertRaises(RuntimeError):
            await self.controls._in_small_room(TEACHER, "!dm:x")

    async def test_the_other_member_of_a_direct_message_is_checked(self) -> None:
        await self.start()
        self.main.members = [TEACHER, STUDENT]
        self.assertTrue(await self.controls._in_small_room(TEACHER, "!dm:x"))
        self.main.members = [TEACHER, STUDENT, "@third:x"]
        self.assertFalse(await self.controls._in_small_room(TEACHER, "!group:x"))
