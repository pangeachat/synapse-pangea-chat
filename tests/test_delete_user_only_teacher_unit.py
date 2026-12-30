"""Which courses a user is the only teacher of (#464)."""

from types import SimpleNamespace
from typing import AbstractSet, Any, Collection, Dict, FrozenSet, Optional, Set, Tuple
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from synapse_pangea_chat.delete_user import only_teacher

from .moderation_doubles import DbPoolDouble

ME = "@me:test"
OTHER = "@other:test"
COURSE = "!course:test"
PLAIN = "!plain:test"


class _Store:
    def __init__(self, rooms: Set[str], deactivated: Set[str]) -> None:
        self._rooms = rooms
        self._deactivated = deactivated

    async def get_rooms_for_user(self, user_id: str) -> FrozenSet[str]:
        return frozenset(self._rooms)

    async def deactivated(self, _store: object, ids: Collection[str]) -> Set[str]:
        return {u for u in ids if u in self._deactivated}


class _Api:
    def __init__(
        self,
        store: _Store,
        plans: Dict[str, dict],
        levels: Optional[Dict[str, int]] = None,
    ) -> None:
        self._hs = SimpleNamespace(get_datastores=lambda: SimpleNamespace(main=store))
        self._plans = plans
        self._levels = levels

    async def get_room_state(self, room_id: str, event_filter: object) -> dict:
        plan = self._plans.get(room_id)
        if plan is None:
            return {}
        state: Dict[Tuple[str, str], Any] = {
            ("pangea.course_plan", ""): SimpleNamespace(content=plan)
        }
        if self._levels is not None:
            version = SimpleNamespace(
                msc4289_creator_power_enabled=False, implicit_room_creator=True
            )
            state[("m.room.create", "")] = SimpleNamespace(
                content={"creator": OTHER}, sender=OTHER, room_version=version
            )
            state[("m.room.power_levels", "")] = SimpleNamespace(
                content={"users": self._levels}, sender=OTHER, room_version=version
            )
        return state


class TestCoursesOnlyTaughtBy(IsolatedAsyncioTestCase):
    async def _sole(
        self,
        teachers: Dict[str, FrozenSet[str]],
        deactivated: AbstractSet[str] = frozenset(),
        levels: Optional[Dict[str, int]] = None,
    ) -> list:
        store = _Store(set(teachers), set(deactivated))
        api = _Api(store, {COURSE: {"uuid": "p"}}, levels)

        async def admins(_api: object, room_id: str) -> FrozenSet[str]:
            return teachers[room_id]

        with (
            patch.object(only_teacher, "course_admins", admins),
            patch.object(only_teacher, "deactivated", store.deactivated),
        ):
            return await only_teacher.courses_only_taught_by(api, ME)

    async def test_only_teacher_of_a_course(self) -> None:
        self.assertEqual(await self._sole({COURSE: frozenset({ME})}), [COURSE])

    async def test_another_active_teacher_lets_her_go(self) -> None:
        self.assertEqual(await self._sole({COURSE: frozenset({ME, OTHER})}), [])

    async def test_the_only_owner_is_refused_while_only_admins_stay(self) -> None:
        # Her owner level stays listed on the erased account, so the admins
        # left could not delete the course.
        both = {COURSE: frozenset({ME, OTHER})}
        self.assertEqual(await self._sole(both, levels={ME: 150, OTHER: 100}), [COURSE])
        self.assertEqual(await self._sole(both, levels={ME: 150, OTHER: 150}), [])
        self.assertEqual(await self._sole(both, levels={ME: 100, OTHER: 150}), [])

    async def test_a_deactivated_co_teacher_does_not_count(self) -> None:
        self.assertEqual(
            await self._sole({COURSE: frozenset({ME, OTHER})}, {OTHER}), [COURSE]
        )

    async def test_a_room_without_a_course_plan_is_not_a_course(self) -> None:
        self.assertEqual(await self._sole({PLAIN: frozenset({ME})}), [])

    async def test_a_student_of_the_course_is_not_its_teacher(self) -> None:
        self.assertEqual(await self._sole({COURSE: frozenset({OTHER})}), [])

    async def test_an_already_deactivated_account_is_no_teacher(self) -> None:
        # A repeated delete of an account already deactivated, not yet parted
        # from its course, goes ahead as before: she teaches nothing any more.
        self.assertEqual(await self._sole({COURSE: frozenset({ME})}, {ME}), [])


class TestDeactivatedReadsTheUsersTable(IsolatedAsyncioTestCase):
    """The read itself, run on SQLite (Synapse's other engine); the E2E tests
    run it on PostgreSQL."""

    async def test_answers_which_accounts_are_deactivated(self) -> None:
        pool = DbPoolDouble()
        pool.connection.executescript(
            "CREATE TABLE users (name TEXT PRIMARY KEY, deactivated SMALLINT);"
            "INSERT INTO users VALUES ('@a:test', 0), ('@b:test', 1),"
            " ('@c:test', 1);"
        )
        store = SimpleNamespace(db_pool=pool)

        self.assertEqual(
            await only_teacher.deactivated(store, ["@a:test", "@b:test"]),
            {"@b:test"},
        )
        self.assertEqual(await only_teacher.deactivated(store, ["@a:test"]), set())
        self.assertEqual(await only_teacher.deactivated(store, []), set())
