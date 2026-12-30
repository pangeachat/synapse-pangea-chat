"""The only teacher of a course cannot leave it nor step down (#466).

The leave rule's whole path runs here without a homeserver: the course and
teacher read from the event's room state, the deactivated read on SQLite
(Synapse's other engine; the E2E tests run it on PostgreSQL), and the lock it
shares with account delete (#464)."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, FrozenSet, List, Optional, Tuple
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from synapse.api.errors import SynapseError

from synapse_pangea_chat.delete_user import only_teacher, only_teacher_leave
from synapse_pangea_chat.delete_user.delete_user import (
    DELETE_LOCK_KEY,
    DELETE_LOCK_NAME,
)
from synapse_pangea_chat.joined_via import module_write

from .moderation_doubles import DbPoolDouble

ME = "@me:test"
OTHER = "@other:test"
STUDENT = "@student:test"
REMOTE = "@me:elsewhere"
COURSE = "!course:test"


def _event(content: Dict[str, Any], sender: str = ME) -> Any:
    return SimpleNamespace(
        content=content,
        sender=sender,
        room_version=SimpleNamespace(
            msc4289_creator_power_enabled=False, implicit_room_creator=True
        ),
    )


def _state(plan: Optional[Dict[str, Any]] = None) -> Dict[Tuple[str, str], Any]:
    state = {
        ("m.room.create", ""): _event({"creator": ME}),
        ("m.room.power_levels", ""): _event({"users": {ME: 100, OTHER: 100}}),
        ("m.room.member", ME): _event({"membership": "join"}),
        ("m.room.member", OTHER): _event({"membership": "join"}, OTHER),
        ("m.room.member", STUDENT): _event({"membership": "join"}, STUDENT),
    }
    if plan is not None:
        state[("pangea.course_plan", "")] = _event(plan)
    return state


def _leave(
    user: str = ME,
    sender: Optional[str] = None,
    content: Optional[Dict[str, Any]] = None,
) -> Any:
    return SimpleNamespace(
        type="m.room.member",
        state_key=user,
        sender=sender or user,
        room_id=COURSE,
        content={"membership": "leave", **(content or {})},
        is_state=lambda: True,
    )


def _power(users: Dict[str, int], sender: str = ME) -> Any:
    return SimpleNamespace(
        type="m.room.power_levels",
        state_key="",
        sender=sender,
        room_id=COURSE,
        content={"users": users},
        is_state=lambda: True,
    )


class _Locks:
    def __init__(self) -> None:
        self.taken: List[Tuple[str, str]] = []

    @asynccontextmanager
    async def acquire_lock(self, name: str, key: str) -> AsyncIterator[None]:
        self.taken.append((name, key))
        yield


class _Api:
    def __init__(self, store: Any, locks: _Locks) -> None:
        self._hs = SimpleNamespace(
            get_datastores=lambda: SimpleNamespace(main=store),
            get_worker_locks_handler=lambda: locks,
        )
        self.callbacks: Dict[str, Any] = {}

    def register_third_party_rules_callbacks(self, **callbacks: Any) -> None:
        self.callbacks.update(callbacks)

    def is_mine(self, user_id: str) -> bool:
        return user_id.endswith(":test")


class TestOnlyTeacherLeave(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        pool = DbPoolDouble()
        pool.connection.executescript(
            "CREATE TABLE users (name TEXT PRIMARY KEY, deactivated SMALLINT);"
            f"INSERT INTO users VALUES ('{ME}', 0), ('{OTHER}', 0),"
            f" ('{STUDENT}', 0);"
        )
        self.pool = pool
        self.locks = _Locks()
        self.api = _Api(SimpleNamespace(db_pool=pool), self.locks)
        self.rule = only_teacher_leave.OnlyTeacherLeave(self.api)
        self.teachers: FrozenSet[str] = frozenset({ME})

    def _deactivate(self, user_id: str) -> None:
        self.pool.connection.execute(
            "UPDATE users SET deactivated = 1 WHERE name = ?", (user_id,)
        )

    async def _check(self, event: Any, state: Any) -> Tuple[bool, Any]:
        async def admins(_api: object, room_id: str) -> FrozenSet[str]:
            self.assertEqual(room_id, COURSE)
            return self.teachers

        with patch.object(only_teacher, "course_admins", admins):
            return await self.api.callbacks["check_event_allowed"](event, state)

    async def _assert_refused(self, event: Any, state: Any) -> None:
        with self.assertRaises(SynapseError) as raised:
            await self._check(event, state)
        self.assertEqual(raised.exception.code, 409)
        self.assertEqual(raised.exception.errcode, "PANGEA_ONLY_TEACHER")
        self.assertEqual(raised.exception.msg, "only_teacher")

    async def test_the_only_teacher_may_not_leave_her_course(self) -> None:
        await self._assert_refused(_leave(), _state({"uuid": "p"}))
        # Checked under the lock account delete holds (#464).
        self.assertEqual(self.locks.taken, [(DELETE_LOCK_NAME, DELETE_LOCK_KEY)])

    async def test_a_teacher_with_an_active_co_teacher_leaves(self) -> None:
        self.teachers = frozenset({ME, OTHER})
        self.assertEqual(
            await self._check(_leave(), _state({"uuid": "p"})), (True, None)
        )

    async def test_the_only_owner_may_not_leave_while_admins_stay(self) -> None:
        # Her owner level stays listed after she leaves, so the admins left
        # could neither delete the course nor make anyone its owner.
        self.teachers = frozenset({ME, OTHER})
        state = _state({"uuid": "p"})
        state[("m.room.power_levels", "")] = _event({"users": {ME: 150, OTHER: 100}})
        await self._assert_refused(_leave(), state)

    async def test_an_owner_leaves_when_another_owner_stays(self) -> None:
        self.teachers = frozenset({ME, OTHER})
        state = _state({"uuid": "p"})
        state[("m.room.power_levels", "")] = _event({"users": {ME: 150, OTHER: 150}})
        self.assertEqual(await self._check(_leave(), state), (True, None))

    async def test_an_admin_leaves_an_owned_course(self) -> None:
        self.teachers = frozenset({ME, OTHER})
        state = _state({"uuid": "p"})
        state[("m.room.power_levels", "")] = _event({"users": {ME: 100, OTHER: 150}})
        self.assertEqual(await self._check(_leave(), state), (True, None))

    async def test_the_only_owner_may_step_down_to_admin(self) -> None:
        # Below the owner level she is no longer the course's highest, so the
        # admins can still delete it: only her leave is refused.
        self.teachers = frozenset({ME, OTHER})
        state = _state({"uuid": "p"})
        state[("m.room.power_levels", "")] = _event({"users": {ME: 150, OTHER: 100}})
        self.assertEqual(
            await self._check(_power({ME: 100, OTHER: 100}), state), (True, None)
        )

    async def test_the_only_teacher_may_not_step_down(self) -> None:
        await self._assert_refused(_power({ME: 50}), _state({"uuid": "p"}))
        self.assertEqual(self.locks.taken, [(DELETE_LOCK_NAME, DELETE_LOCK_KEY)])

    async def test_a_teacher_with_an_active_co_teacher_steps_down(self) -> None:
        self.assertEqual(
            await self._check(_power({ME: 0, OTHER: 100}), _state({"uuid": "p"})),
            (True, None),
        )

    async def test_a_hand_over_in_one_change_is_allowed(self) -> None:
        # Before it, she is the only teacher; the change promotes another.
        state = _state({"uuid": "p"})
        state[("m.room.power_levels", "")] = _event({"users": {ME: 100}})
        self.assertEqual(
            await self._check(_power({ME: 0, STUDENT: 100}), state), (True, None)
        )

    async def test_a_step_down_to_a_deactivated_co_teacher_is_refused(self) -> None:
        self._deactivate(OTHER)
        await self._assert_refused(_power({ME: 0, OTHER: 100}), _state({"uuid": "p"}))

    async def test_lowering_someone_else_is_allowed(self) -> None:
        self.assertEqual(
            await self._check(_power({ME: 100, OTHER: 0}), _state({"uuid": "p"})),
            (True, None),
        )
        self.assertEqual(self.locks.taken, [])

    async def test_a_step_down_outside_a_course_is_allowed(self) -> None:
        self.assertEqual(await self._check(_power({ME: 0}), _state()), (True, None))

    async def test_a_deactivated_co_teacher_does_not_count(self) -> None:
        self.teachers = frozenset({ME, OTHER})
        self._deactivate(OTHER)
        await self._assert_refused(_leave(), _state({"uuid": "p"}))

    async def test_a_student_leaves_without_the_lock(self) -> None:
        self.assertEqual(
            await self._check(_leave(STUDENT), _state({"uuid": "p"})), (True, None)
        )
        self.assertEqual(self.locks.taken, [])

    async def test_a_room_without_a_course_plan_is_not_a_course(self) -> None:
        self.assertEqual(await self._check(_leave(), _state()), (True, None))
        self.assertEqual(self.locks.taken, [])

    async def test_a_deactivated_teacher_is_parted_without_the_lock(self) -> None:
        # Synapse parts a deleted account from its rooms after marking it
        # deactivated; the delete that did so may still hold the lock.
        self._deactivate(ME)
        self.assertEqual(
            await self._check(_leave(), _state({"uuid": "p"})), (True, None)
        )
        self.assertEqual(self.locks.taken, [])

    async def test_a_kick_is_not_a_leave(self) -> None:
        self.assertEqual(
            await self._check(_leave(ME, sender=OTHER), _state({"uuid": "p"})),
            (True, None),
        )

    async def test_a_module_write_leaves_as_room_delete_does(self) -> None:
        with module_write():
            allowed = await self._check(
                _leave(content={"pangea.room_deleted": True}), _state({"uuid": "p"})
            )
        self.assertEqual(allowed, (True, None))

    async def test_a_remote_member_is_not_checked(self) -> None:
        state = _state({"uuid": "p"})
        state[("m.room.member", REMOTE)] = _event({"membership": "join"}, REMOTE)
        self.assertEqual(await self._check(_leave(REMOTE), state), (True, None))

    async def test_other_events_pass(self) -> None:
        message = SimpleNamespace(
            type="m.room.message",
            state_key=None,
            sender=ME,
            room_id=COURSE,
            content={"body": "hi"},
            is_state=lambda: False,
        )
        self.assertEqual(
            await self._check(message, _state({"uuid": "p"})), (True, None)
        )
