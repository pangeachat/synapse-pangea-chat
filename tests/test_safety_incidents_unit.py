"""The Safety page's record: `pangea_safety_incidents` (admin-dash#105).

Two principles are under test, and most tests here are one of them:

- **Snapshot at the moment of the incident.** Sender, text and course are
  captured when it happens and never recomputed - so a learner who leaves a
  course before the verdict still lands on it.
- **Moderation never waits on the record.** A block is refused and a
  redaction is sent first; the row is written after, with the final outcome,
  and a row that fails is retried.

The store runs against a real SQLite database through Synapse's own
parameter converter (`tests/moderation_doubles.py` says why), and Tier 1 and
Tier 2 are driven through the real `ChatModeration` handlers.
"""

import asyncio
import logging
import sqlite3
import unittest
from types import SimpleNamespace
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    cast,
)
from unittest.mock import AsyncMock, create_autospec, patch

from synapse.logging.context import (
    LoggingContext,
    current_context,
    make_deferred_yieldable,
)
from synapse.module_api import NOT_SPAM, ModuleApi
from twisted.internet import defer

from synapse_pangea_chat.moderation import ChatModeration
from synapse_pangea_chat.moderation.choreo_client import moderate_text
from synapse_pangea_chat.moderation.courses import (
    COURSE_PLAN_EVENT_TYPE,
    CREATE_EVENT_TYPE,
    MEMBER_EVENT_TYPE,
    POWER_LEVELS_EVENT_TYPE,
    ChatCourses,
    is_course_admin_in,
)
from synapse_pangea_chat.moderation.courses import (
    SPACE_CHILD_EVENT_TYPE as SPACE_CHILD,
)
from synapse_pangea_chat.moderation.courses import (
    SPACE_PARENT_EVENT_TYPE as SPACE_PARENT,
)
from synapse_pangea_chat.moderation.dispatch import ModerationJob
from synapse_pangea_chat.moderation.incidents import (
    _CREATE_INCIDENTS_SQL,
    ACTION_BLOCKED,
    ACTION_KEPT,
    ACTION_PRESERVED,
    ACTION_REDACTED,
    ACTION_REPORTED,
    CREATE_STATEMENTS,
    OUTCOME_FAILED,
    OUTCOME_PENDING,
    OUTCOME_REMOVED,
    OUTCOME_SKIPPED,
    OUTCOME_UNKNOWN,
    SOURCE_MODERATION,
    SOURCE_NAME,
    STATEMENTS,
    Incident,
    IncidentStore,
    IncidentWriteError,
    create_tables,
    merge_action,
    merge_incident,
    merge_outcome,
    name_incident_id,
    next_updated_ms,
    read_outbox,
    remark_outbox,
    settle_outbox,
)
from synapse_pangea_chat.moderation.recorder import IncidentRecorder
from synapse_pangea_chat.moderation.room_names import (
    MAX_MEMBERS,
    NAME_EVENT_TYPE,
    RoomNames,
    RoomSnapshot,
    label_from_state,
    snapshot_from_state,
)

from .moderation_doubles import (
    DbPoolDouble,
    EventStoreDouble,
    HomeServerDouble,
    MetricReader,
    sqlite_engine,
    tier1_refusal_code,
)
from .sentry_doubles import capture_sentry
from .test_moderation_unit import (
    MODERATE_TEXT,
    FakeEvent,
    _config,
    _event,
    _module_api,
    _tier2_config,
    _tier2_module,
)

STUDENT = "@learner:example.org"
TEACHER = "@teacher:example.org"
OUTSIDER = "@outsider:example.org"
COURSE_A = "!course-a:example.org"
COURSE_B = "!course-b:example.org"
ROOM = "!room:example.org"


# ---------------------------------------------------------------------------
# A small world of courses, for the course rule
# ---------------------------------------------------------------------------


def _state_event(content: Mapping[str, Any], sender: str = TEACHER) -> Any:
    return SimpleNamespace(
        content=dict(content),
        sender=sender,
        room_version=SimpleNamespace(
            msc4289_creator_power_enabled=False, implicit_room_creator=True
        ),
    )


class CourseWorld:
    """Rooms, their course plans and power levels, and a TIMELINE of who
    joined and left where - so a test can ask what was true at a position.

    Every change takes the next stream position. "The learner leaves before
    the verdict" is a test that changes the world after the incident's
    position; the course rule must still answer as of that position.
    """

    def __init__(self) -> None:
        self.plans: Dict[str, bool] = {}
        self.levels: Dict[str, Dict[str, int]] = {}
        self.created: Dict[str, int] = {}
        self.timeline: List[Tuple[int, str, str, bool]] = []
        self.position = 0
        self.links: List[Tuple[int, str, str, bool, bool]] = []
        self.dead_parents: Set[Tuple[str, str]] = set()
        self.reads: List[str] = []
        self.error: Optional[Exception] = None
        self.names: List[Tuple[int, str, str]] = []
        self.display_names: Dict[str, str] = {}
        self.name_error: Optional[Exception] = None

    def _tick(self) -> int:
        self.position += 1
        return self.position

    def room(self, room_id: str, *, course: bool, **levels: int) -> None:
        self.plans[room_id] = course
        self.levels[room_id] = {f"@{k}:example.org": v for k, v in levels.items()}
        self.created.setdefault(room_id, self._tick())

    def join(self, user_id: str, room_id: str) -> None:
        self.timeline.append((self._tick(), user_id, room_id, True))

    def leave(self, user_id: str, room_id: str) -> None:
        self.timeline.append((self._tick(), user_id, room_id, False))

    def joined_at(self, user_id: str, room_id: str, position: int) -> bool:
        joined = False
        for at, user, room, is_join in self.timeline:
            if at <= position and user == user_id and room == room_id:
                joined = is_join
        return joined

    @property
    def joined(self) -> Dict[str, Set[str]]:
        """Who is joined where NOW."""
        result: Dict[str, Set[str]] = {}
        for _at, user, room, _join in self.timeline:
            if self.joined_at(user, room, self.position):
                result.setdefault(user, set()).add(room)
        return result

    def link(
        self, parent: str, child: str, *, back: bool = True, live: bool = True
    ) -> None:
        """`child` names `parent` in `m.space.parent` (emptied unless `live`);
        with `back`, the parent also lists it in a live `m.space.child`."""
        self.links.append((self._tick(), parent, child, True, back))
        if not live:
            self.dead_parents.add((parent, child))

    def unlink(self, parent: str, child: str) -> None:
        self.links.append((self._tick(), parent, child, False, False))

    def _links_at(self, position: int) -> Dict[Tuple[str, str], bool]:
        """`(parent, child) -> linked back` for each live link at `position`."""
        live: Dict[Tuple[str, str], bool] = {}
        for at, parent, child, on, back in self.links:
            if at <= position:
                if on:
                    live[(parent, child)] = back
                else:
                    live.pop((parent, child), None)
        return live

    def _state(self, room_id: str, position: int) -> Dict[Any, Any]:
        if self.error is not None:
            raise self.error
        if self.created.get(room_id, 10**9) > position:
            return {}
        state: Dict[Any, Any] = {
            (CREATE_EVENT_TYPE, ""): _state_event({"type": "m.space"}),
            (POWER_LEVELS_EVENT_TYPE, ""): _state_event(
                {"users": dict(self.levels.get(room_id, {}))}
            ),
        }
        if self.plans.get(room_id):
            state[(COURSE_PLAN_EVENT_TYPE, "")] = _state_event({"uuid": "plan"})
        for (parent, child), back in self._links_at(position).items():
            if child == room_id:
                via = {} if (parent, child) in self.dead_parents else {"via": ["x"]}
                state[(SPACE_PARENT, parent)] = _state_event(via)
            if parent == room_id and back:
                state[(SPACE_CHILD, child)] = _state_event({"via": ["example.org"]})
        for user in {user for _at, user, room, _join in self.timeline}:
            if self.joined_at(user, room_id, position):
                state[(MEMBER_EVENT_TYPE, user)] = _state_event(
                    {"membership": "join"}, sender=user
                )
        return state

    async def state_at(
        self, room_id: str, keys: Sequence[Tuple[str, Optional[str]]], position: int
    ) -> Dict[Any, Any]:
        """The given keys of the room's state at `position`; a key with no
        state key reads every state key of its type."""
        self.reads.append(room_id)
        return {
            key: event
            for key, event in self._state(room_id, position).items()
            if any(t == key[0] and k in (None, key[1]) for t, k in keys)
        }

    def rename(self, room_id: str, name: str) -> None:
        self.names.append((self._tick(), room_id, name))

    async def name_state(self, room_id: str, position: int) -> Dict[Any, Any]:
        """The room's name and joined members at `position`, as
        `moderation.room_names` reads them."""
        if self.name_error is not None:
            raise self.name_error
        state: Dict[Any, Any] = {}
        for at, room, name in self.names:
            if at <= position and room == room_id:
                state[(NAME_EVENT_TYPE, "")] = _state_event({"name": name})
        users = {user for _at, user, room, _join in self.timeline if room == room_id}
        for user in users:
            if self.joined_at(user, room_id, position):
                content: Dict[str, Any] = {"membership": "join"}
                if user in self.display_names:
                    content["displayname"] = self.display_names[user]
                state[(MEMBER_EVENT_TYPE, user)] = _state_event(content, sender=user)
        return state

    def room_names(self) -> RoomNames:
        return RoomNames(
            read_state=self.name_state, current_position=lambda: self.position
        )

    async def read_state(self, room_id: str, user_id: str) -> Dict[Any, Any]:
        """Current state, for the read endpoint's admin check."""
        return self._state(room_id, self.position)

    def courses(self) -> ChatCourses:
        return ChatCourses(
            state_at=self.state_at,
            current_position=lambda: self.position,
            joined_courses=self.joined_courses,
        )

    async def joined_courses(self, user_id: str) -> Set[str]:
        """Joined rooms with a course plan, as the module's one query reads."""
        if self.error is not None:
            raise self.error
        return {r for r in self.joined.get(user_id, set()) if self.plans.get(r)}


def _classroom() -> CourseWorld:
    """A learner and a teacher in course A; the teacher also teaches B and
    is a learner in nothing; both sit in ROOM, a chat of course A."""
    world = CourseWorld()
    world.room(COURSE_A, course=True, teacher=100)
    world.room(COURSE_B, course=True, teacher=100)
    world.room(ROOM, course=False)
    world.link(COURSE_A, ROOM)
    for room in (COURSE_A, ROOM):
        world.join(STUDENT, room)
    for room in (COURSE_A, COURSE_B, ROOM):
        world.join(TEACHER, room)
    return world


def _incident(**overrides: Any) -> Incident:
    fields: Dict[str, Any] = {
        "incident_id": "mod:$e1",
        "source": SOURCE_MODERATION,
        "action": ACTION_KEPT,
        "outcome": None,
        "subject_id": STUDENT,
        "reporter_id": None,
        "room_id": ROOM,
        "event_id": "$e1",
        "course_ids": (COURSE_A,),
        "categories": ("harassment",),
        "self_harm": False,
        "rule": None,
        "top_score": 0.3,
        "text": "the text",
        "reason": None,
        "created_ms": 1000,
        "updated_ms": 1000,
    }
    fields.update(overrides)
    return Incident(**fields)


def _store(db_pool: Optional[DbPoolDouble] = None) -> Tuple[IncidentStore, Any]:
    store = EventStoreDouble()
    if db_pool is not None:
        store.db_pool = db_pool
    homeserver = HomeServerDouble(store)
    return IncidentStore(homeserver), homeserver


def _rows(db_pool: DbPoolDouble) -> List[Tuple[Any, ...]]:
    exists = db_pool.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'pangea_safety_incidents'"
    ).fetchone()
    if exists is None:
        return []
    return db_pool.connection.execute(
        "SELECT incident_id, action, outcome, course_ids, categories, self_harm, "
        "text, reason, subject_id, event_id, rule, top_score, updated_ms "
        "FROM pangea_safety_incidents ORDER BY incident_id"
    ).fetchall()


# ---------------------------------------------------------------------------
# The merge rules
# ---------------------------------------------------------------------------


class TestMergeRules(unittest.TestCase):
    def test_categories_are_unioned_in_first_seen_order(self) -> None:
        merged = merge_incident(
            _incident(categories=("harassment", "hate")),
            _incident(categories=("hate", "violence")),
        )
        self.assertEqual(merged.categories, ("harassment", "hate", "violence"))

    def test_self_harm_only_turns_on(self) -> None:
        on = merge_incident(_incident(self_harm=False), _incident(self_harm=True))
        self.assertTrue(on.self_harm)
        stays = merge_incident(_incident(self_harm=True), _incident(self_harm=False))
        self.assertTrue(stays.self_harm, "a later verdict cleared self_harm")

    def test_the_score_keeps_its_maximum(self) -> None:
        self.assertEqual(
            merge_incident(
                _incident(top_score=0.9), _incident(top_score=0.2)
            ).top_score,
            0.9,
        )
        self.assertEqual(
            merge_incident(
                _incident(top_score=0.2), _incident(top_score=0.9)
            ).top_score,
            0.9,
        )
        self.assertEqual(
            merge_incident(
                _incident(top_score=0.4), _incident(top_score=None)
            ).top_score,
            0.4,
        )
        self.assertEqual(
            merge_incident(
                _incident(top_score=None), _incident(top_score=0.4)
            ).top_score,
            0.4,
        )

    def test_the_action_only_moves_up(self) -> None:
        order = [ACTION_KEPT, ACTION_REDACTED, ACTION_PRESERVED]
        for i, lower in enumerate(order):
            for higher in order[i:]:
                self.assertEqual(merge_action(lower, higher), higher)
                self.assertEqual(
                    merge_action(higher, lower),
                    higher,
                    f"{lower} after {higher} moved the action down",
                )

    def test_an_action_outside_the_order_is_kept(self) -> None:
        self.assertEqual(merge_action(ACTION_BLOCKED, ACTION_PRESERVED), ACTION_BLOCKED)
        self.assertEqual(merge_action(ACTION_REPORTED, ACTION_KEPT), ACTION_REPORTED)

    def test_no_attempt_never_changes_the_outcome(self) -> None:
        for existing in (
            None,
            OUTCOME_PENDING,
            OUTCOME_REMOVED,
            OUTCOME_FAILED,
            OUTCOME_SKIPPED,
            OUTCOME_UNKNOWN,
        ):
            self.assertEqual(merge_outcome(existing, None), existing)

    def test_removed_is_final(self) -> None:
        for new in (OUTCOME_PENDING, OUTCOME_FAILED, OUTCOME_SKIPPED, OUTCOME_UNKNOWN):
            self.assertEqual(merge_outcome(OUTCOME_REMOVED, new), OUTCOME_REMOVED)

    def test_a_later_attempt_supersedes_failed_skipped_and_unknown(self) -> None:
        for existing in (OUTCOME_FAILED, OUTCOME_SKIPPED, OUTCOME_UNKNOWN, None):
            for new in (
                OUTCOME_PENDING,
                OUTCOME_REMOVED,
                OUTCOME_FAILED,
                OUTCOME_UNKNOWN,
            ):
                self.assertEqual(merge_outcome(existing, new), new)

    def test_skipped_fills_only_an_empty_outcome(self) -> None:
        self.assertEqual(merge_outcome(None, OUTCOME_SKIPPED), OUTCOME_SKIPPED)
        for existing in (OUTCOME_FAILED, OUTCOME_UNKNOWN, OUTCOME_PENDING):
            self.assertEqual(
                merge_outcome(existing, OUTCOME_SKIPPED),
                existing,
                "a skipped redaction erased what an earlier attempt established",
            )

    def test_the_outcome_is_independent_of_the_action(self) -> None:
        merged = merge_incident(
            _incident(action=ACTION_REDACTED, outcome=OUTCOME_REMOVED),
            _incident(action=ACTION_PRESERVED, outcome=None),
        )
        self.assertEqual(
            (merged.action, merged.outcome), (ACTION_PRESERVED, OUTCOME_REMOVED)
        )

    def test_the_snapshot_is_the_first_writes(self) -> None:
        merged = merge_incident(
            _incident(text="first", course_ids=(COURSE_A,), created_ms=1),
            _incident(text="second", course_ids=(COURSE_B,), created_ms=2),
        )
        self.assertEqual(
            (merged.text, merged.course_ids, merged.created_ms),
            ("first", (COURSE_A,), 1),
        )

    def test_updated_ms_strictly_increases(self) -> None:
        self.assertEqual(next_updated_ms(5000, 4000), 5001)
        self.assertEqual(next_updated_ms(5000, 5000), 5001)
        self.assertEqual(next_updated_ms(5000, 9000), 9000)


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


class TestIncidentSqlRunsOnSqlite(unittest.TestCase):
    def test_every_statement_names_a_safety_table(self) -> None:
        for sql in STATEMENTS:
            self.assertIn("pangea_safety_incident", sql)

    def test_the_statements_parse_on_sqlite(self) -> None:
        import sqlite3

        connection = sqlite3.connect(":memory:")
        try:
            for sql in CREATE_STATEMENTS:
                connection.execute(sqlite_engine().convert_param_style(sql))
        finally:
            connection.close()


class TestIncidentStore(unittest.IsolatedAsyncioTestCase):
    async def test_a_course_reads_its_incidents_in_order_and_no_others(self) -> None:
        db_pool = DbPoolDouble()
        store, _hs = _store(db_pool)
        await store.insert(_incident(incident_id="mod:$b", created_ms=20))
        await store.insert(_incident(incident_id="mod:$a", created_ms=20))
        await store.insert(_incident(incident_id="mod:$c", created_ms=10))
        await store.insert(
            _incident(incident_id="mod:$other", course_ids=(COURSE_B,), created_ms=5)
        )
        await store.insert(
            _incident(
                incident_id="mod:$both", course_ids=(COURSE_A, COURSE_B), created_ms=30
            )
        )
        rows = await store.for_course(COURSE_A)
        self.assertEqual(
            [row.incident_id for row in rows],
            ["mod:$c", "mod:$a", "mod:$b", "mod:$both"],
        )
        self.assertEqual(
            [row.incident_id for row in await store.for_course(COURSE_B)],
            ["mod:$other", "mod:$both"],
        )

    async def test_insert_is_idempotent_and_returns_the_first_write(self) -> None:
        db_pool = DbPoolDouble()
        store, _hs = _store(db_pool)
        first = await store.insert(_incident(incident_id="report:r1", text="first"))
        again = await store.insert(_incident(incident_id="report:r1", text="second"))
        self.assertEqual(again.text, "first")
        self.assertEqual(first.text, "first")
        self.assertEqual(len(_rows(db_pool)), 1)

    async def test_a_row_is_never_written_without_its_courses(self) -> None:
        store, _hs = _store()
        with self.assertRaises(ValueError):
            await store.insert(_incident(course_ids=None))
        with self.assertRaises(ValueError):
            await store.upsert_verdict(_incident(course_ids=None))

    async def test_nul_is_replaced_and_everything_else_is_verbatim(self) -> None:
        db_pool = DbPoolDouble()
        store, _hs = _store(db_pool)
        await store.insert(
            _incident(
                text="a\x00b é\n\t<b>", reason="why\x00not", course_ids=(COURSE_A,)
            )
        )
        row = (await store.for_course(COURSE_A))[0]
        self.assertEqual(row.text, "a␀b é\n\t<b>")
        self.assertEqual(row.reason, "why␀not")

    async def test_the_merge_lands_and_updated_ms_moves_only_on_a_change(self) -> None:
        db_pool = DbPoolDouble()
        store, homeserver = _store(db_pool)
        await store.upsert_verdict(_incident(updated_ms=1000))
        before = await store.get("mod:$e1")
        assert before is not None
        await store.upsert_verdict(_incident(updated_ms=1000))
        unchanged = await store.get("mod:$e1")
        self.assertEqual(unchanged, before, "a repeat with nothing new changed the row")

        await store.upsert_verdict(
            _incident(
                action=ACTION_PRESERVED,
                categories=("self_harm",),
                self_harm=True,
                top_score=0.95,
            )
        )
        after = await store.get("mod:$e1")
        assert after is not None
        self.assertEqual(after.action, ACTION_PRESERVED)
        self.assertEqual(after.categories, ("harassment", "self_harm"))
        self.assertTrue(after.self_harm)
        self.assertEqual(after.top_score, 0.95)
        self.assertGreater(after.updated_ms, before.updated_ms)

    async def test_a_later_self_harm_verdict_keeps_the_first_writes_courses(
        self,
    ) -> None:
        """A direct message is private (Will on synapse#450): a verdict that
        first finds self-harm adds no course to a row its first write filed
        under none. A managed sender's Protected courses are on that first
        write already (`recorder`)."""
        store, _hs = _store()
        await store.upsert_verdict(_incident(course_ids=()))
        await store.upsert_verdict(
            _incident(course_ids=(COURSE_A,), categories=("self_harm",), self_harm=True)
        )
        row = await store.get("mod:$e1")
        assert row is not None
        self.assertTrue(row.self_harm)
        self.assertEqual(row.course_ids, ())
        self.assertEqual(await store.for_course(COURSE_A), [])

    async def test_upsert_returns_the_outcome_it_replaced(self) -> None:
        store, _hs = _store()
        self.assertIsNone(await store.upsert_verdict(_incident(outcome=OUTCOME_FAILED)))
        self.assertEqual(
            await store.upsert_verdict(_incident(outcome=OUTCOME_PENDING)),
            OUTCOME_FAILED,
        )

    async def test_set_outcome_never_replaces_removed(self) -> None:
        store, _hs = _store()
        await store.insert(_incident(outcome=OUTCOME_REMOVED))
        self.assertFalse(await store.set_outcome("mod:$e1", OUTCOME_FAILED))
        row = await store.get("mod:$e1")
        assert row is not None
        self.assertEqual(row.outcome, OUTCOME_REMOVED)

    async def test_set_outcome_can_be_conditional(self) -> None:
        store, homeserver = _store()
        await store.insert(_incident(outcome=OUTCOME_PENDING, attempt_id="a"))
        self.assertFalse(
            await store.set_outcome("mod:$e1", OUTCOME_UNKNOWN, attempt_id="b"),
            "a result from an attempt that does not own the row was written",
        )
        self.assertFalse(
            await store.set_outcome("mod:$e1", OUTCOME_UNKNOWN, only_if=OUTCOME_FAILED)
        )
        self.assertTrue(
            await store.set_outcome(
                "mod:$e1", OUTCOME_UNKNOWN, attempt_id="a", only_if=OUTCOME_PENDING
            )
        )
        self.assertFalse(
            await store.set_outcome("mod:$e1", OUTCOME_REMOVED, only_if=OUTCOME_PENDING)
        )


# ---------------------------------------------------------------------------
# The forward outbox (admin-dash#300)
# ---------------------------------------------------------------------------


class _RollbackPool(DbPoolDouble):
    """The shared double, plus the rollback a real transaction does when its
    function raises: what makes "the same transaction" testable."""

    async def runInteraction(self, desc: str, func: Any, *args: Any, **kw: Any) -> Any:
        try:
            return await super().runInteraction(desc, func, *args, **kw)
        except BaseException:
            self.connection.rollback()
            raise


def _outbox(db_pool: DbPoolDouble) -> Dict[str, Tuple[int, bool, bool]]:
    rows = db_pool.connection.execute(
        "SELECT incident_id, revision, dirty, parked "
        "FROM pangea_safety_incident_outbox"
    ).fetchall()
    return {row[0]: (int(row[1]), bool(row[2]), bool(row[3])) for row in rows}


async def _in_txn(db_pool: DbPoolDouble, func: Callable[[Any], Any]) -> Any:
    return await db_pool.runInteraction("test", func)


class TestForwardOutbox(unittest.IsolatedAsyncioTestCase):
    async def test_every_write_path_marks_the_outbox(self) -> None:
        db_pool = DbPoolDouble()
        store, homeserver = _store(db_pool)
        await store.insert(_incident(outcome=OUTCOME_PENDING, attempt_id="a"))
        self.assertEqual(_outbox(db_pool)["mod:$e1"], (1, True, False))
        await store.insert(_incident(text="again"))  # an existing row: no write
        self.assertEqual(_outbox(db_pool)["mod:$e1"][0], 1)

        await _in_txn(db_pool, lambda txn: settle_outbox(txn, [("mod:$e1", 1)], []))
        self.assertEqual(_outbox(db_pool)["mod:$e1"], (1, False, False))

        await store.upsert_verdict(_incident(top_score=0.9))
        self.assertEqual(_outbox(db_pool)["mod:$e1"], (2, True, False))
        await store.upsert_verdict(_incident(top_score=0.9))  # nothing new
        self.assertEqual(_outbox(db_pool)["mod:$e1"][0], 2)

        homeserver.clock.advance(1.0)
        self.assertTrue(
            await store.set_outcome("mod:$e1", OUTCOME_UNKNOWN, attempt_id="a")
        )
        self.assertEqual(_outbox(db_pool)["mod:$e1"][0], 3)

        await store.upsert_verdict(
            _incident(outcome=OUTCOME_PENDING, attempt_id="b", top_score=0.9)
        )
        self.assertEqual(_outbox(db_pool)["mod:$e1"][0], 4)
        self.assertTrue(await store.abandon_attempt("mod:$e1", "b"))
        self.assertEqual(_outbox(db_pool)["mod:$e1"], (5, True, False))

        await store.upsert_verdict(_incident(incident_id="mod:$new"))
        self.assertEqual(_outbox(db_pool)["mod:$new"], (1, True, False))

    async def test_a_failed_mark_undoes_the_incident_write(self) -> None:
        db_pool = _RollbackPool()
        store, _hs = _store(db_pool)
        await store.ensure_table()

        def refuse_the_mark(sql: str, _args: Any) -> None:
            if "INSERT INTO pangea_safety_incident_outbox" in sql:
                raise RuntimeError("outbox write refused")

        db_pool.on_statement = refuse_the_mark
        with self.assertRaises(RuntimeError):
            await store.insert(_incident())
        db_pool.on_statement = None
        self.assertEqual(_rows(db_pool), [], "an incident was stored without a mark")
        self.assertEqual(_outbox(db_pool), {})

        await store.insert(_incident())
        db_pool.on_statement = refuse_the_mark
        with self.assertRaises(RuntimeError):
            await store.upsert_verdict(_incident(top_score=0.99))
        db_pool.on_statement = None
        row = await store.get("mod:$e1")
        assert row is not None
        self.assertEqual(row.top_score, 0.3, "an update was stored without a mark")

    async def test_a_failed_incident_write_leaves_no_mark(self) -> None:
        db_pool = _RollbackPool()
        store, _hs = _store(db_pool)
        await store.ensure_table()

        def refuse_the_row(sql: str, _args: Any) -> None:
            # The incident row's own INSERT, not the course index or the mark.
            if sql.lstrip().startswith("INSERT INTO pangea_safety_incidents\n"):
                raise sqlite3.IntegrityError("refused")

        db_pool.on_statement = refuse_the_row
        with self.assertRaises(IncidentWriteError):
            await store.insert(_incident())
        db_pool.on_statement = None
        self.assertEqual(_outbox(db_pool), {})

    async def test_the_read_is_oldest_first_bounded_and_whole(self) -> None:
        db_pool = DbPoolDouble()
        store, _hs = _store(db_pool)
        await store.insert(_incident(incident_id="mod:$c", updated_ms=30))
        await store.insert(_incident(incident_id="mod:$a", updated_ms=10))
        await store.insert(
            _incident(
                incident_id="report:r1",
                updated_ms=20,
                text="dm text",
                course_ids=(COURSE_A, COURSE_B),
            )
        )
        entries, more = await _in_txn(db_pool, lambda txn: read_outbox(txn, 2))
        self.assertTrue(more)
        self.assertEqual([e.incident_id for e in entries], ["mod:$a", "report:r1"])
        second = entries[1].incident
        assert second is not None
        self.assertEqual(second.text, "dm text")
        self.assertEqual(second.course_ids, (COURSE_A, COURSE_B))
        self.assertEqual(entries[1].revision, 1)
        entries, more = await _in_txn(db_pool, lambda txn: read_outbox(txn, 3))
        self.assertFalse(more)
        self.assertEqual(len(entries), 3)

    async def test_a_mark_whose_row_is_gone_is_read_without_an_incident(
        self,
    ) -> None:
        db_pool = DbPoolDouble()
        store, _hs = _store(db_pool)
        await store.insert(_incident())
        db_pool.connection.execute("DELETE FROM pangea_safety_incidents")
        entries, _more = await _in_txn(db_pool, lambda txn: read_outbox(txn, 20))
        self.assertEqual(
            [(e.incident_id, e.incident) for e in entries], [("mod:$e1", None)]
        )

    async def test_settle_clears_only_the_revision_sent(self) -> None:
        db_pool = DbPoolDouble()
        store, _hs = _store(db_pool)
        await store.insert(_incident())
        entries, _ = await _in_txn(db_pool, lambda txn: read_outbox(txn, 20))
        await store.upsert_verdict(_incident(top_score=0.8))  # lands in flight
        sent = [(e.incident_id, e.revision) for e in entries]
        await _in_txn(db_pool, lambda txn: settle_outbox(txn, sent, []))
        self.assertEqual(_outbox(db_pool)["mod:$e1"], (2, True, False))

    async def test_a_parked_mark_waits_for_reconciliation(self) -> None:
        db_pool = DbPoolDouble()
        store, _hs = _store(db_pool)
        await store.insert(_incident(updated_ms=10))
        await _in_txn(db_pool, lambda txn: settle_outbox(txn, [], [("mod:$e1", 1)]))
        self.assertEqual(_outbox(db_pool)["mod:$e1"], (1, False, True))
        entries, more = await _in_txn(db_pool, lambda txn: read_outbox(txn, 20))
        self.assertEqual((entries, more), ([], False))
        # Reconciliation bounded well above the row's change still unparks it.
        await _in_txn(db_pool, lambda txn: remark_outbox(txn, 10**12))
        self.assertEqual(_outbox(db_pool)["mod:$e1"], (2, True, False))
        entries, _ = await _in_txn(db_pool, lambda txn: read_outbox(txn, 20))
        self.assertEqual([e.revision for e in entries], [2])

    async def test_a_new_write_unparks(self) -> None:
        db_pool = DbPoolDouble()
        store, _hs = _store(db_pool)
        await store.insert(_incident())
        await _in_txn(db_pool, lambda txn: settle_outbox(txn, [], [("mod:$e1", 1)]))
        await store.upsert_verdict(_incident(top_score=0.7))
        self.assertEqual(_outbox(db_pool)["mod:$e1"], (2, True, False))

    async def test_reconciliation_marks_what_unmarked_code_wrote(self) -> None:
        """A rollback window: code without the outbox wrote an incident and
        changed another; neither has a mark. Re-marking from the bound finds
        both and leaves an older delivered one alone."""
        db_pool = DbPoolDouble()
        store, _hs = _store(db_pool)
        await store.insert(_incident(incident_id="mod:$old", updated_ms=100))
        await store.insert(_incident(incident_id="mod:$changed", updated_ms=200))
        await _in_txn(
            db_pool,
            lambda txn: settle_outbox(txn, [("mod:$old", 1), ("mod:$changed", 1)], []),
        )
        # The reverted code: plain writes, no mark.
        db_pool.connection.execute(
            "UPDATE pangea_safety_incidents SET updated_ms = 900 "
            "WHERE incident_id = 'mod:$changed'"
        )
        db_pool.connection.execute(
            "INSERT INTO pangea_safety_incidents (incident_id, source, action, "
            "room_id, course_ids, categories, self_harm, created_ms, updated_ms) "
            "VALUES ('mod:$unmarked', 'moderation', 'kept', '!r:hs', '[]', '[]', "
            "0, 950, 950)"
        )
        db_pool.connection.commit()
        await _in_txn(db_pool, lambda txn: remark_outbox(txn, 500))
        outbox = _outbox(db_pool)
        self.assertEqual(outbox["mod:$old"], (1, False, False))
        self.assertEqual(outbox["mod:$changed"], (2, True, False))
        self.assertEqual(outbox["mod:$unmarked"], (1, True, False))

    async def test_no_watermark_marks_everything(self) -> None:
        db_pool = DbPoolDouble()
        store, _hs = _store(db_pool)
        await store.insert(_incident(incident_id="mod:$a", updated_ms=1))
        await _in_txn(db_pool, lambda txn: settle_outbox(txn, [("mod:$a", 1)], []))
        await _in_txn(db_pool, lambda txn: remark_outbox(txn, None))
        self.assertEqual(_outbox(db_pool)["mod:$a"], (2, True, False))

    async def test_the_forwarder_can_create_the_tables_first(self) -> None:
        db_pool = DbPoolDouble()
        await _in_txn(db_pool, create_tables)
        await _in_txn(db_pool, create_tables)  # idempotent
        entries, more = await _in_txn(db_pool, lambda txn: read_outbox(txn, 20))
        self.assertEqual((entries, more), ([], False))


# ---------------------------------------------------------------------------
# The course rule
# ---------------------------------------------------------------------------


DM = "!dm:example.org"


class TestChatCourses(unittest.IsolatedAsyncioTestCase):
    async def test_a_course_chat_reaches_only_its_own_course(self) -> None:
        """The learner is in A and B; a chat of A reaches A, never B."""
        world = _classroom()
        world.join(STUDENT, COURSE_B)
        self.assertEqual(
            await world.courses().for_room(ROOM, world.position), (COURSE_A,)
        )

    async def test_the_course_space_itself_is_its_own_course(self) -> None:
        world = _classroom()
        self.assertEqual(
            await world.courses().for_room(COURSE_A, world.position), (COURSE_A,)
        )

    async def test_a_chat_no_course_owns_reaches_no_course(self) -> None:
        """A direct message between two learners of course A."""
        world = _classroom()
        world.room(DM, course=False)
        world.join(STUDENT, DM)
        world.join(OUTSIDER, DM)
        self.assertEqual(await world.courses().for_room(DM, world.position), ())

    async def test_a_parent_the_course_does_not_link_back_is_no_course(
        self,
    ) -> None:
        """A room can name any space its parent; only the course's own
        `m.space.child` makes it the course's chat."""
        world = _classroom()
        world.room(DM, course=False)
        world.link(COURSE_B, DM, back=False)
        self.assertEqual(await world.courses().for_room(DM, world.position), ())

    async def test_a_removed_parent_link_is_no_course(self) -> None:
        """The chat's `m.space.parent` was emptied; the course's own child
        link alone does not make it the course's chat."""
        world = _classroom()
        world.room(DM, course=False)
        world.link(COURSE_B, DM, live=False)
        self.assertEqual(await world.courses().for_room(DM, world.position), ())

    async def test_a_parent_without_a_course_plan_is_no_course(self) -> None:
        world = _classroom()
        space = "!space:example.org"
        world.room(space, course=False)
        world.room(DM, course=False)
        world.link(space, DM)
        self.assertEqual(await world.courses().for_room(DM, world.position), ())

    async def test_the_parent_is_read_as_of_the_position_not_now(self) -> None:
        """The chat moved from A to B after the incident: it stays A's."""
        world = _classroom()
        at_incident = world.position
        world.unlink(COURSE_A, ROOM)
        world.link(COURSE_B, ROOM)
        courses = world.courses()
        self.assertEqual(await courses.for_room(ROOM, at_incident), (COURSE_A,))
        self.assertEqual(await courses.for_room(ROOM, world.position), (COURSE_B,))

    async def test_a_read_that_fails_is_an_error_and_not_no_course(self) -> None:
        world = _classroom()
        world.error = RuntimeError("store down")
        with self.assertRaises(RuntimeError):
            await world.courses().for_room(ROOM, world.position)

    async def test_a_creator_with_no_power_levels_event_is_an_admin(self) -> None:
        """No `m.room.power_levels` in the room: the spec gives the creator
        100 in every room version, so the creator is a course admin, not a
        student - in a v11 room as much as in a v12 one."""
        create = SimpleNamespace(
            content={"type": "m.space"},
            sender=TEACHER,
            room_version=SimpleNamespace(
                msc4289_creator_power_enabled=False, implicit_room_creator=True
            ),
        )
        state = {
            (CREATE_EVENT_TYPE, ""): create,
            (COURSE_PLAN_EVENT_TYPE, ""): _state_event({"uuid": "plan"}),
            (MEMBER_EVENT_TYPE, TEACHER): _state_event({"membership": "join"}),
            (MEMBER_EVENT_TYPE, STUDENT): _state_event({"membership": "join"}),
        }
        self.assertTrue(is_course_admin_in(state, TEACHER))

    async def test_admin_and_student_predicates(self) -> None:
        world = _classroom()
        state = await world.read_state(COURSE_A, TEACHER)
        self.assertTrue(is_course_admin_in(state, TEACHER))
        state = await world.read_state(COURSE_A, STUDENT)
        self.assertFalse(is_course_admin_in(state, STUDENT))
        world.leave(TEACHER, COURSE_A)
        departed = await world.read_state(COURSE_A, TEACHER)
        self.assertFalse(
            is_course_admin_in(departed, TEACHER), "a departed admin still counts"
        )
        plain = await world.read_state(ROOM, TEACHER)
        self.assertFalse(is_course_admin_in(plain, TEACHER))


# ---------------------------------------------------------------------------
# Tier 1
# ---------------------------------------------------------------------------

PHONE_TEXT = "call me at 415-555-2671"


def _tier1(world: CourseWorld) -> Tuple[ChatModeration, HomeServerDouble, DbPoolDouble]:
    homeserver = HomeServerDouble()
    module = ChatModeration(_module_api(homeserver), _config())
    module._recorder.courses = world.courses()
    module._recorder.room_names = world.room_names()
    return module, homeserver, homeserver.store.db_pool


class TestTier1RecordsEveryBlock(unittest.IsolatedAsyncioTestCase):
    async def test_a_block_is_written_before_the_refusal(self) -> None:
        world = _classroom()
        module, _hs, db_pool = _tier1(world)
        result = await module.check_event_for_spam(_event(PHONE_TEXT, sender=STUDENT))
        tier1_refusal_code(result)
        rows = _rows(db_pool)
        self.assertEqual(len(rows), 1)
        (
            incident_id,
            action,
            outcome,
            course_ids,
            _cats,
            self_harm,
            text,
            _r,
            subject,
            event_id,
            rule,
            _score,
            _updated,
        ) = rows[0]
        self.assertTrue(incident_id.startswith("block:"))
        self.assertEqual(action, ACTION_BLOCKED)
        self.assertIsNone(outcome)
        self.assertEqual(course_ids, f'["{COURSE_A}"]')
        self.assertEqual(text, PHONE_TEXT)
        self.assertEqual(subject, STUDENT)
        self.assertIsNone(event_id)
        self.assertEqual(rule, "contact_details")
        self.assertFalse(self_harm)

    async def test_a_clean_message_writes_nothing(self) -> None:
        module, _hs, db_pool = _tier1(_classroom())
        await module.check_event_for_spam(_event("hello there", sender=STUDENT))
        self.assertEqual(db_pool.interactions, [])

    async def test_a_failed_write_still_refuses_and_is_retried(self) -> None:
        world = _classroom()
        module, homeserver, db_pool = _tier1(world)
        reader = MetricReader()
        reader.snapshot("pangea_safety_incident_write_failed_total", kind="block")
        db_pool.error = RuntimeError("database down")
        result = await module.check_event_for_spam(_event(PHONE_TEXT, sender=STUDENT))
        tier1_refusal_code(result)
        self.assertEqual(
            reader.delta("pangea_safety_incident_write_failed_total", kind="block"), 1.0
        )
        db_pool.error = None
        homeserver.clock.advance(1.0)
        rows = _rows(db_pool)
        self.assertEqual(len(rows), 1, "the captured block was not retried")
        self.assertEqual(rows[0][6], PHONE_TEXT)

    async def test_the_refusal_does_not_wait_on_the_write(self) -> None:
        """A write that never completes still lets the refusal out."""
        module, _hs, _db = _tier1(_classroom())
        never: "defer.Deferred[bool]" = defer.Deferred()

        async def _hang(_incident: Any) -> bool:
            return await make_deferred_yieldable(never)

        with patch.object(module._recorder, "record_block", _hang):
            result = await module.check_event_for_spam(
                _event(PHONE_TEXT, sender=STUDENT)
            )
        tier1_refusal_code(result)
        self.assertFalse(never.called)
        # Let the detached write finish now, so it is not left parked for the
        # garbage collector to finish at some arbitrary later point (see
        # `RecordingClock.stop`).
        never.callback(True)

    async def test_the_detached_write_has_its_own_logging_context(self) -> None:
        """The write outlives the refused request, so it must not run in -
        and later resume - that request's logging context."""
        module, _hs, _db = _tier1(_classroom())
        seen: List[Any] = []

        async def _record(_incident: Any) -> bool:
            seen.append(current_context())
            return True

        with patch.object(module._recorder, "record_block", _record):
            with LoggingContext(name="tier1-request", server_name="test") as request:
                tier1_refusal_code(
                    await module.check_event_for_spam(
                        _event(PHONE_TEXT, sender=STUDENT)
                    )
                )
        self.assertEqual(len(seen), 1)
        self.assertIsNot(seen[0], request)

    async def test_a_course_lookup_that_fails_still_writes_the_row(self) -> None:
        """The lookup fails: the row is written at once, with no courses, and
        counted - never held back waiting for a course."""
        world = _classroom()
        module, _hs, db_pool = _tier1(world)
        reader = MetricReader()
        reader.snapshot("pangea_safety_incident_courses_unresolved_total")
        world.error = RuntimeError("state unreadable")
        sent = capture_sentry(self)
        tier1_refusal_code(
            await module.check_event_for_spam(_event(PHONE_TEXT, sender=STUDENT))
        )
        rows = _rows(db_pool)
        self.assertEqual(len(rows), 1, "the row was held back")
        self.assertEqual(rows[0][3], "[]")
        self.assertEqual(rows[0][6], PHONE_TEXT)
        self.assertEqual(
            [e["reason"] for e in sent], ["safety.incident.courses_unresolved"]
        )
        self.assertEqual(
            reader.delta("pangea_safety_incident_courses_unresolved_total"), 1.0
        )

    async def test_five_failed_retries_lose_the_row_loudly(self) -> None:
        module, homeserver, db_pool = _tier1(_classroom())
        reader = MetricReader()
        reader.snapshot("pangea_safety_incident_lost_total", kind="block")
        db_pool.error = RuntimeError("database down")
        sent = capture_sentry(self)
        with self.assertLogs(
            "synapse.modules.synapse_pangea_chat.moderation", level="WARNING"
        ) as logs:
            tier1_refusal_code(
                await module.check_event_for_spam(_event(PHONE_TEXT, sender=STUDENT))
            )
            attempts_before = len(db_pool.interactions)
            for seconds in (1, 2, 4, 8, 16):
                homeserver.clock.advance(seconds)
        self.assertEqual(
            len(db_pool.interactions) - attempts_before, 5, "not five retries"
        )
        self.assertEqual(
            reader.delta("pangea_safety_incident_lost_total", kind="block"), 1.0
        )
        self.assertTrue(any("not written after every retry" in m for m in logs.output))
        # One Sentry report with no id: the log line is a warning, so it is
        # not a second, id-bearing event.
        self.assertFalse(any(m.startswith("ERROR") for m in logs.output))
        self.assertEqual([s["reason"] for s in sent], ["safety.incident.lost"])
        self.assertEqual(sent[0]["context"], {"kind": "block"})
        self.assertEqual(sent[0]["tags"]["error_type"], "RuntimeError")
        homeserver.clock.advance(64)
        self.assertEqual(len(db_pool.interactions) - attempts_before, 5)


# ---------------------------------------------------------------------------
# Tier 2
# ---------------------------------------------------------------------------


def _verdict(*categories: str, scores: Optional[Dict[str, float]] = None) -> AsyncMock:
    mock = create_autospec(moderate_text)
    result: Dict[str, Any] = {
        "flagged": True,
        "categories": list(categories),
        "evaluated": True,
    }
    if scores is not None:
        result["category_scores"] = scores
    mock.return_value = result
    return cast(AsyncMock, mock)


def _job(
    event_id: str = "$e1", text: str = "you are awful", **extra: Any
) -> ModerationJob:
    return ModerationJob(
        event_id=event_id,
        room_id=ROOM,
        sender=STUDENT,
        text=text,
        enqueued_at=0.0,
        **extra,
    )


def _refusing_incidents(db_pool: DbPoolDouble) -> Dict[str, bool]:
    """Make the incident table refuse every statement until `["on"]` is
    False; nothing else refuses."""
    refuse = {"on": True}

    def _refuse_incidents(sql: str, _args: Any) -> None:
        if refuse["on"] and "pangea_safety_incidents" in sql:
            raise RuntimeError("incident table refuses")

    db_pool.on_statement = _refuse_incidents
    return refuse


def _run_the_retries(homeserver: Any) -> None:
    for seconds in (1, 2, 4, 8, 16, 32):
        homeserver.clock.advance(seconds)


class Tier2Case(unittest.IsolatedAsyncioTestCase):
    def _module(
        self,
        world: Optional[CourseWorld] = None,
        store: Optional[EventStoreDouble] = None,
    ) -> Tuple[ChatModeration, ModuleApi, HomeServerDouble, DbPoolDouble]:
        homeserver = HomeServerDouble(store)
        api = _module_api(homeserver)
        module = _tier2_module(self, api, _tier2_config())
        world = world or _classroom()
        module._recorder.courses = world.courses()
        module._recorder.room_names = world.room_names()
        return module, api, homeserver, homeserver.store.db_pool

    async def _queue(self, module: ChatModeration, event: Any) -> ModerationJob:
        assert module._dispatcher is not None
        queued: List[ModerationJob] = []
        with patch.object(
            module._dispatcher,
            "enqueue",
            side_effect=_accepting(queued),
        ):
            await module.on_new_event(event, {})
        self.assertEqual(len(queued), 1)
        return queued[0]

    async def _row(self, module: ChatModeration, event_id: str = "$e1") -> Incident:
        row = await module._incidents.get(f"mod:{event_id}")
        assert row is not None, "no incident row"
        return row


class TestTier2RecordsEveryVerdict(Tier2Case):
    async def test_below_threshold_is_recorded_kept(self) -> None:
        module, api, _hs, _db = self._module()
        with patch(MODERATE_TEXT, _verdict("harassment", scores={"harassment": 0.3})):
            await module._check_and_redact(_job())
        cast(AsyncMock, api.create_and_send_event_into_room).assert_not_awaited()
        row = await self._row(module)
        self.assertEqual(
            (row.action, row.outcome, row.source),
            (ACTION_KEPT, None, SOURCE_MODERATION),
        )
        self.assertEqual(row.categories, ("harassment",))
        self.assertEqual(row.top_score, 0.3)
        self.assertEqual(row.course_ids, (COURSE_A,))
        self.assertEqual(row.text, "you are awful")
        self.assertEqual(row.subject_id, STUDENT)
        self.assertEqual(row.event_id, "$e1")

    async def test_self_harm_is_recorded_preserved_and_not_redacted(self) -> None:
        module, api, _hs, _db = self._module()
        with patch(MODERATE_TEXT, _verdict("harassment", "self-harm/intent")):
            await module._check_and_redact(_job())
        cast(AsyncMock, api.create_and_send_event_into_room).assert_not_awaited()
        row = await self._row(module)
        self.assertEqual((row.action, row.outcome), (ACTION_PRESERVED, None))
        self.assertTrue(row.self_harm)
        self.assertEqual(row.categories, ("harassment", "self_harm"))

    async def test_an_unrecognised_self_harm_name_is_still_self_harm(self) -> None:
        module, _api, _hs, _db = self._module()
        with patch(MODERATE_TEXT, _verdict("self-harm/invented")):
            await module._check_and_redact(_job())
        row = await self._row(module)
        self.assertTrue(row.self_harm)
        self.assertIn("self_harm", row.categories)

    async def test_a_redaction_is_sent_before_its_row_is_written(self) -> None:
        """Moderation first: nothing is written before the send, and the row
        lands after it, once, with the final outcome - never `pending`."""
        module, api, _hs, _db = self._module()
        seen: List[Optional[Incident]] = []

        async def _send(event_dict: Dict[str, Any]) -> None:
            seen.append(await module._incidents.get("mod:$e1"))

        cast(AsyncMock, api.create_and_send_event_into_room).side_effect = _send
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job())
        self.assertEqual(seen, [None], "a row was written before the send")
        row = await self._row(module)
        self.assertEqual((row.action, row.outcome), (ACTION_REDACTED, OUTCOME_REMOVED))

    async def test_a_redaction_is_sent_when_its_row_is_not_written(self) -> None:
        """The incident table refuses; nothing else does. The message is
        still redacted, and the row lands on the retry with its outcome."""
        module, api, homeserver, db_pool = self._module()
        refuse = _refusing_incidents(db_pool)
        reader = MetricReader()
        reader.snapshot("pangea_safety_incident_write_failed_total", kind="verdict")
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job())
        cast(AsyncMock, api.create_and_send_event_into_room).assert_awaited_once()
        self.assertEqual(
            reader.delta("pangea_safety_incident_write_failed_total", kind="verdict"),
            1.0,
        )
        refuse["on"] = False
        _run_the_retries(homeserver)
        row = await self._row(module)
        self.assertEqual((row.action, row.outcome), (ACTION_REDACTED, OUTCOME_REMOVED))

        module, api, homeserver, db_pool = self._module()
        refuse = _refusing_incidents(db_pool)
        cast(AsyncMock, api.create_and_send_event_into_room).side_effect = RuntimeError(
            "send refused"
        )
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job())
        refuse["on"] = False
        _run_the_retries(homeserver)
        row = await self._row(module)
        self.assertEqual((row.action, row.outcome), (ACTION_REDACTED, OUTCOME_FAILED))

    async def test_a_course_lookup_failure_still_redacts_and_records(self) -> None:
        """The lookup fails: the message is redacted anyway, and the row is
        written with no courses - counted, so the gap is visible."""
        world = _classroom()
        module, api, _hs, _db = self._module(world)
        reader = MetricReader()
        reader.snapshot("pangea_safety_incident_courses_unresolved_total")
        world.error = RuntimeError("state unreadable")
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job())
        cast(AsyncMock, api.create_and_send_event_into_room).assert_awaited_once()
        row = await self._row(module)
        self.assertEqual(row.course_ids, ())
        self.assertEqual((row.action, row.outcome), (ACTION_REDACTED, OUTCOME_REMOVED))
        self.assertEqual(
            reader.delta("pangea_safety_incident_courses_unresolved_total"), 1.0
        )

    async def test_a_repeat_verdict_merges(self) -> None:
        module, api, _hs, _db = self._module()
        with patch(MODERATE_TEXT, _verdict("harassment", scores={"harassment": 0.3})):
            await module._check_and_redact(_job())
        with patch(MODERATE_TEXT, _verdict("self-harm/intent")):
            await module._check_and_redact(_job())
        with patch(MODERATE_TEXT, _verdict("hate", scores={"hate": 0.1})):
            await module._check_and_redact(_job())
        row = await self._row(module)
        self.assertEqual(row.action, ACTION_PRESERVED)
        self.assertEqual(row.categories, ("harassment", "self_harm", "hate"))
        self.assertTrue(row.self_harm)
        self.assertEqual(row.top_score, 0.3)
        cast(AsyncMock, api.create_and_send_event_into_room).assert_not_awaited()

    async def test_a_send_that_raises_and_did_not_land_is_failed(self) -> None:
        module, api, _hs, _db = self._module()
        cast(AsyncMock, api.create_and_send_event_into_room).side_effect = RuntimeError(
            "send refused"
        )
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job())
        self.assertEqual((await self._row(module)).outcome, OUTCOME_FAILED)

    async def test_a_send_that_raises_after_landing_is_removed(self) -> None:
        store = EventStoreDouble()
        module, api, _hs, _db = self._module(store=store)

        async def _land_then_raise(event_dict: Dict[str, Any]) -> None:
            store.redacted = True
            raise RuntimeError("raised after the write")

        cast(AsyncMock, api.create_and_send_event_into_room).side_effect = (
            _land_then_raise
        )
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job())
        self.assertEqual((await self._row(module)).outcome, OUTCOME_REMOVED)

    async def test_a_send_whose_landing_cannot_be_read_is_unknown(self) -> None:
        store = EventStoreDouble()
        module, api, _hs, _db = self._module(store=store)

        async def _vanish_then_raise(event_dict: Dict[str, Any]) -> None:
            store.missing = True
            raise RuntimeError("raised")

        cast(AsyncMock, api.create_and_send_event_into_room).side_effect = (
            _vanish_then_raise
        )
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job())
        self.assertEqual((await self._row(module)).outcome, OUTCOME_UNKNOWN)

    async def test_a_message_already_gone_is_removed(self) -> None:
        module, api, _hs, _db = self._module(store=EventStoreDouble(redacted=True))
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job())
        cast(AsyncMock, api.create_and_send_event_into_room).assert_not_awaited()
        self.assertEqual((await self._row(module)).outcome, OUTCOME_REMOVED)

    async def test_a_redaction_declined_by_the_claim_is_skipped(self) -> None:
        module, api, _hs, _db = self._module()
        assert module._dispatcher is not None
        with patch.object(
            type(module._dispatcher),
            "actions_permitted",
            new_callable=lambda: property(lambda _self: False),
        ):
            with patch(MODERATE_TEXT, _verdict("harassment")):
                await module._check_and_redact(_job())
        cast(AsyncMock, api.create_and_send_event_into_room).assert_not_awaited()
        self.assertEqual((await self._row(module)).outcome, OUTCOME_SKIPPED)

    async def test_a_skip_puts_back_what_an_earlier_attempt_established(self) -> None:
        module, api, _hs, _db = self._module()
        cast(AsyncMock, api.create_and_send_event_into_room).side_effect = RuntimeError(
            "send refused"
        )
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job())
        self.assertEqual((await self._row(module)).outcome, OUTCOME_FAILED)
        assert module._dispatcher is not None
        with patch.object(
            type(module._dispatcher),
            "actions_permitted",
            new_callable=lambda: property(lambda _self: False),
        ):
            with patch(MODERATE_TEXT, _verdict("harassment")):
                await module._check_and_redact(_job())
        self.assertEqual((await self._row(module)).outcome, OUTCOME_FAILED)


def _accepting(queued: List[ModerationJob]) -> Callable[[ModerationJob], bool]:
    """`Tier2Dispatcher.enqueue`, accepting every job into `queued`."""

    def _enqueue(job: ModerationJob) -> bool:
        queued.append(job)
        return True

    return _enqueue


def _sent_event(world: CourseWorld, body: str, event_id: str = "$e1") -> Any:
    """A message as `on_new_event` sees it: persisted, with its stream
    position set - the next one in the world's timeline."""
    event = FakeEvent(body, sender=STUDENT, event_id=event_id)
    world.position += 1
    event.internal_metadata = SimpleNamespace(stream_ordering=world.position)
    return event


class TestCourseIsFrozenAtQueueTime(Tier2Case):
    async def test_a_learner_who_leaves_before_the_verdict_lands_on_the_course(
        self,
    ) -> None:
        world = _classroom()
        module, _api, _hs, _db = self._module(world)
        job = await self._queue(module, _sent_event(world, "you are awful"))
        self.assertEqual(job.position, world.position)
        world.leave(STUDENT, COURSE_A)
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(job)
        self.assertEqual(
            (await self._row(module)).course_ids,
            (COURSE_A,),
            "the course was read at verdict time, after the learner had left",
        )

    async def test_a_chat_moved_to_another_course_before_the_read(self) -> None:
        """The window a lookup scheduled for later cannot close: the chat
        moves from A to B between the queue and ANY read. The answer must
        still be A, and only A."""
        world = _classroom()
        module, _api, _hs, _db = self._module(world)
        job = await self._queue(module, _sent_event(world, "you are awful"))
        world.unlink(COURSE_A, ROOM)
        world.link(COURSE_B, ROOM)
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(job)
        self.assertEqual((await self._row(module)).course_ids, (COURSE_A,))

    async def test_a_retried_row_carries_the_courses_it_resolved(self) -> None:
        """The courses resolve, the write fails, and the learner then moves
        from A to B while every later lookup fails: the retry carries the
        courses it already had, and never looks them up again."""
        world = _classroom()
        module, api, homeserver, db_pool = self._module(world)
        job = await self._queue(module, _sent_event(world, "you are awful"))
        reader = MetricReader()
        reader.snapshot("pangea_safety_incident_courses_unresolved_total")
        refuse = _refusing_incidents(db_pool)
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(job)
        cast(AsyncMock, api.create_and_send_event_into_room).assert_awaited_once()
        refuse["on"] = False
        world.leave(STUDENT, COURSE_A)
        world.join(STUDENT, COURSE_B)
        world.error = RuntimeError("state unreadable")
        _run_the_retries(homeserver)
        row = await self._row(module)
        self.assertEqual(row.course_ids, (COURSE_A,))
        self.assertEqual((row.action, row.outcome), (ACTION_REDACTED, OUTCOME_REMOVED))
        self.assertEqual(
            reader.delta("pangea_safety_incident_courses_unresolved_total"), 0.0
        )

    async def test_on_new_event_reads_no_state(self) -> None:
        world = _classroom()
        module, _api, homeserver, _db = self._module(world)
        await self._queue(module, _sent_event(world, "hello"))
        homeserver.clock.run_pending()
        self.assertEqual(world.reads, [], "queueing a message read state")


class TestABlockKeepsTheCoursesItResolved(unittest.IsolatedAsyncioTestCase):
    async def test_a_retry_writes_the_courses_of_the_block(self) -> None:
        world = _classroom()
        module, homeserver, db_pool = _tier1(world)
        refuse = {"on": True}

        def _refuse_incidents(sql: str, _args: Any) -> None:
            if refuse["on"] and sql.lstrip().startswith("INSERT INTO pangea_safety"):
                raise RuntimeError("insert refused")

        db_pool.on_statement = _refuse_incidents
        tier1_refusal_code(
            await module.check_event_for_spam(_event(PHONE_TEXT, sender=STUDENT))
        )
        world.leave(STUDENT, COURSE_A)
        world.join(STUDENT, COURSE_B)
        refuse["on"] = False
        homeserver.clock.advance(1.0)
        self.assertEqual(_rows(db_pool)[0][3], f'["{COURSE_A}"]')


class TestACancellationDoesNotLoseTheFinding(Tier2Case):
    async def test_cancelled_while_preserving(self) -> None:
        module, _api, homeserver, _db = self._module()

        async def _cancelled(job: Any, category: str) -> None:
            raise defer.CancelledError()

        with patch.object(module, "_record_preserved", _cancelled):
            with patch(MODERATE_TEXT, _verdict("self-harm/intent")):
                with self.assertRaises(defer.CancelledError):
                    await module._check_and_redact(_job())
        homeserver.clock.advance(1.0)
        row = await self._row(module)
        self.assertEqual(row.action, ACTION_PRESERVED)
        self.assertTrue(row.self_harm)

    async def test_cancelled_at_the_claim_before_a_redaction(self) -> None:
        """Cancelled at the claim, before anything is sent: the finding is
        not lost, and the row says the redaction was decided and not sent."""
        module, api, homeserver, _db = self._module()

        async def _cancelled(job: Any, category: str) -> None:
            raise defer.CancelledError()

        with patch.object(module, "_may_redact", _cancelled):
            with patch(MODERATE_TEXT, _verdict("harassment")):
                with self.assertRaises(defer.CancelledError):
                    await module._check_and_redact(_job())
        cast(AsyncMock, api.create_and_send_event_into_room).assert_not_awaited()
        homeserver.clock.advance(1.0)
        row = await self._row(module)
        self.assertEqual((row.action, row.outcome), (ACTION_REDACTED, OUTCOME_SKIPPED))


def _transcript(*texts: str, **extra: Any) -> Any:
    """A `pangea.call_transcript` event as the client writes it (#872)."""
    content = {"segments": [{"text": text, "at_ms": 0} for text in texts], **extra}
    return _event(sender=STUDENT, event_type="pangea.call_transcript", content=content)


class TestCallTranscriptsAreRecordedNotRedacted(Tier2Case):
    """A flagged call transcript writes a Safety row and is never redacted or
    blocked (pangeachat/.github#872)."""

    async def test_a_transcript_is_queued_as_its_sender(self) -> None:
        module, _api, _hs, _db = self._module()
        event = _transcript("hello", "you are awful", spoken_by="@peer:example.org")
        job = await self._queue(module, event)
        self.assertEqual(job.text, "hello\nyou are awful")
        self.assertEqual(job.sender, STUDENT)
        self.assertTrue(job.transcript)

    async def test_a_transcript_with_no_text_is_not_queued(self) -> None:
        module, _api, _hs, _db = self._module()
        assert module._dispatcher is not None
        queued: List[ModerationJob] = []
        with patch.object(
            module._dispatcher, "enqueue", side_effect=_accepting(queued)
        ):
            await module.on_new_event(_transcript(" "), {})
            await module.on_new_event(_event(sender=STUDENT, content={}), {})
        self.assertEqual(queued, [])

    async def test_a_flagged_transcript_is_recorded_and_not_redacted(self) -> None:
        module, api, _hs, _db = self._module()
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job(transcript=True))
        cast(AsyncMock, api.create_and_send_event_into_room).assert_not_awaited()
        row = await self._row(module)
        self.assertEqual((row.action, row.outcome), (ACTION_KEPT, None))
        self.assertEqual(row.subject_id, STUDENT)
        self.assertEqual(row.categories, ("harassment",))

    async def test_tier1_never_blocks_a_transcript(self) -> None:
        module, _hs, db_pool = _tier1(_classroom())
        result = await module.check_event_for_spam(_transcript(PHONE_TEXT))
        self.assertIs(result, NOT_SPAM)
        self.assertEqual(db_pool.interactions, [])


class TestAnUnconfirmedScreenIsStillRecorded(Tier2Case):
    async def _screened(self, module: ChatModeration, confirmation: Any) -> None:
        assert module._checker is not None
        screen = {
            "flagged": True,
            "categories": ["self-harm/intent"],
            "evaluated": True,
        }
        with patch.object(
            module._checker, "check", AsyncMock(return_value=confirmation)
        ):
            await module._decide_screened(_job(), screen, False)

    async def test_no_confirmation_records_the_screen_as_left_up(self) -> None:
        module, api, _hs, _db = self._module()
        await self._screened(module, None)
        cast(AsyncMock, api.create_and_send_event_into_room).assert_not_awaited()
        row = await self._row(module)
        self.assertEqual((row.action, row.outcome), (ACTION_KEPT, None))
        self.assertTrue(row.self_harm)

    async def test_a_clean_confirmation_is_the_verdict(self) -> None:
        module, _api, _hs, _db = self._module()
        await self._screened(
            module, {"flagged": False, "categories": [], "evaluated": True}
        )
        self.assertIsNone(await module._incidents.get("mod:$e1"))


class TestAttemptsDoNotOverwriteEachOther(unittest.IsolatedAsyncioTestCase):
    async def test_a_stale_result_cannot_replace_a_later_attempts(self) -> None:
        store, _hs = _store()
        await store.upsert_verdict(
            _incident(action=ACTION_REDACTED, outcome=OUTCOME_PENDING, attempt_id="a")
        )
        await store.upsert_verdict(
            _incident(action=ACTION_REDACTED, outcome=OUTCOME_PENDING, attempt_id="b")
        )
        self.assertTrue(
            await store.set_outcome("mod:$e1", OUTCOME_UNKNOWN, attempt_id="b")
        )
        self.assertFalse(
            await store.set_outcome("mod:$e1", OUTCOME_FAILED, attempt_id="a"),
            "attempt a's late result overwrote attempt b's",
        )
        row = await store.get("mod:$e1")
        assert row is not None
        self.assertEqual(row.outcome, OUTCOME_UNKNOWN)

    async def test_a_new_attempt_moves_updated_ms_even_when_still_pending(self) -> None:
        store, _hs = _store()
        await store.insert(
            _incident(
                action=ACTION_REDACTED,
                outcome=OUTCOME_PENDING,
                attempt_id="crashed",
                updated_ms=1,
            )
        )
        await store.upsert_verdict(
            _incident(
                action=ACTION_REDACTED, outcome=OUTCOME_PENDING, attempt_id="live"
            )
        )
        row = await store.get("mod:$e1")
        assert row is not None
        self.assertEqual(row.attempt_id, "live")
        self.assertGreater(row.updated_ms, 1)


# ---------------------------------------------------------------------------
# What reaches a log
# ---------------------------------------------------------------------------


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class TestNoTextInLogs(Tier2Case):
    SECRET = "zebra-secret-text-0147"

    def _assert_absent(self, capture: _Capture) -> None:
        self.assertTrue(capture.records, "nothing was logged, so nothing was checked")
        for record in capture.records:
            rendered = " ".join(
                [record.getMessage(), repr(record.args), repr(vars(record))]
            )
            self.assertNotIn(self.SECRET, rendered)

    async def test_failing_writes_never_log_the_text(self) -> None:
        capture = _Capture()
        root = logging.getLogger()
        root.addHandler(capture)
        old_level = root.level
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.removeHandler, capture)
        self.addCleanup(root.setLevel, old_level)

        module, _api, homeserver, db_pool = self._module()
        db_pool.error = RuntimeError(f"driver quoting {self.SECRET}")
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job(text=self.SECRET))
        for seconds in (1, 2, 4, 8, 16):
            homeserver.clock.advance(seconds)

        tier1, hs1, db1 = _tier1(_classroom())
        db1.error = RuntimeError(f"driver quoting {self.SECRET}")
        await tier1.check_event_for_spam(
            _event(f"415-555-2671 {self.SECRET}", sender=STUDENT)
        )
        for seconds in (1, 2, 4, 8, 16):
            hs1.clock.advance(seconds)
        self._assert_absent(capture)


# ---------------------------------------------------------------------------
# The recorder's retry, directly
# ---------------------------------------------------------------------------


class TestRecorderRetry(unittest.IsolatedAsyncioTestCase):
    async def test_a_verdict_retry_keeps_the_outcome_it_carried(self) -> None:
        """A row is written after its enforcement, so the outcome it carries
        is final, and the retry writes it as captured."""
        world = _classroom()
        store, homeserver = _store()
        recorder = IncidentRecorder(homeserver, store, world.courses())
        homeserver.store.db_pool.error = RuntimeError("down")
        written, _prior = await recorder.record_verdict(
            _incident(action=ACTION_REDACTED, outcome=OUTCOME_REMOVED, course_ids=None)
        )
        self.assertFalse(written)
        homeserver.store.db_pool.error = None
        homeserver.clock.advance(1.0)
        row = await store.get("mod:$e1")
        assert row is not None
        self.assertEqual((row.action, row.outcome), (ACTION_REDACTED, OUTCOME_REMOVED))
        self.assertEqual(row.course_ids, (COURSE_A,))


class _RealLoggingPool(DbPoolDouble):
    """`db_pool` over SQLite with Synapse's REAL `LoggingTransaction`, which
    logs every statement's arguments to `synapse.storage.SQL` at DEBUG. The
    double the other tests use does not log, so it cannot see this channel."""

    async def runInteraction(
        self, desc: str, func: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        from synapse.storage.database import LoggingTransaction

        txn = LoggingTransaction(
            txn=self.connection.cursor(),
            name=desc,
            server_name="example.org",
            database_engine=sqlite_engine(),
        )
        result = func(txn, *args, **kwargs)
        self.connection.commit()
        return result


class TestNoTextInSynapsesSqlLog(unittest.IsolatedAsyncioTestCase):
    SECRET_TEXT = "quokka-text-5511"
    SECRET_REASON = "quokka-reason-5522"

    async def test_text_and_reason_never_reach_the_sql_debug_log(self) -> None:
        pool = _RealLoggingPool()
        self.addCleanup(pool.connection.close)
        store_double = EventStoreDouble()
        homeserver = HomeServerDouble(store_double)
        store_double.db_pool = pool
        store = IncidentStore(homeserver)
        capture = _Capture()
        sql_logger = logging.getLogger("synapse.storage.SQL")
        sql_logger.addHandler(capture)
        old = sql_logger.level
        sql_logger.setLevel(logging.DEBUG)
        self.addCleanup(sql_logger.removeHandler, capture)
        self.addCleanup(sql_logger.setLevel, old)

        await store.insert(
            _incident(
                incident_id="report:r",
                text=self.SECRET_TEXT,
                reason=self.SECRET_REASON,
            )
        )
        await store.upsert_verdict(_incident(text=self.SECRET_TEXT))
        await store.upsert_verdict(
            _incident(text=self.SECRET_TEXT, action=ACTION_PRESERVED, self_harm=True)
        )
        await store.set_outcome("mod:$e1", OUTCOME_UNKNOWN)
        row = await store.get("report:r")
        assert row is not None
        self.assertEqual((row.text, row.reason), (self.SECRET_TEXT, self.SECRET_REASON))

        self.assertTrue(
            any("[SQL values]" in r.getMessage() for r in capture.records),
            "the SQL debug log captured nothing, so the check is not live",
        )
        for record in capture.records:
            self.assertNotIn(self.SECRET_TEXT, record.getMessage())
            self.assertNotIn(self.SECRET_REASON, record.getMessage())


class TestRoundTwoFindings(Tier2Case):
    """Each test here is a defect a cross-model review reproduced."""

    async def test_an_absurd_score_never_costs_the_self_harm_protection(self) -> None:
        module, api, _hs, _db = self._module()
        with patch(
            MODERATE_TEXT,
            _verdict("self-harm/intent", scores={"self-harm/intent": 10**400}),
        ):
            await module._check_and_redact(_job())
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job())
        cast(AsyncMock, api.create_and_send_event_into_room).assert_not_awaited()
        row = await self._row(module)
        self.assertEqual(row.action, ACTION_PRESERVED)
        self.assertIsNone(row.top_score)

    async def test_a_declined_repeat_gives_ownership_back(self) -> None:
        """Attempt A's send raised and its result is still on its way; a
        second verdict starts attempt B, whose claim is declined. B must put
        back A's outcome AND A's ownership, or A's result can never land."""
        store, _hs = _store()
        await store.upsert_verdict(
            _incident(action=ACTION_REDACTED, outcome=OUTCOME_PENDING, attempt_id="a")
        )
        await store.upsert_verdict(
            _incident(action=ACTION_REDACTED, outcome=OUTCOME_PENDING, attempt_id="b")
        )
        self.assertTrue(await store.abandon_attempt("mod:$e1", "b"))
        self.assertTrue(
            await store.set_outcome("mod:$e1", OUTCOME_UNKNOWN, attempt_id="a"),
            "attempt a's result could not land after b declined",
        )
        row = await store.get("mod:$e1")
        assert row is not None
        self.assertEqual(row.outcome, OUTCOME_UNKNOWN)

    async def test_abandoning_a_first_attempt_is_skipped_and_removed_is_final(
        self,
    ) -> None:
        store, _hs = _store()
        await store.upsert_verdict(
            _incident(action=ACTION_REDACTED, outcome=OUTCOME_PENDING, attempt_id="a")
        )
        self.assertTrue(await store.abandon_attempt("mod:$e1", "a"))
        row = await store.get("mod:$e1")
        assert row is not None
        self.assertEqual(row.outcome, OUTCOME_SKIPPED)
        await store.insert(
            _incident(incident_id="mod:$gone", outcome=OUTCOME_REMOVED, attempt_id="x")
        )
        self.assertFalse(await store.abandon_attempt("mod:$gone", "x"))

    async def test_cancelled_after_the_pending_row_committed(self) -> None:
        """The upsert commits, then the coroutine is cancelled at the re-read.
        Nothing will be sent, so the row must not stay `pending`."""
        module, api, homeserver, _db = self._module()

        async def _cancelled(job: Any) -> None:
            raise defer.CancelledError()

        with patch.object(module, "_redaction_blocker", _cancelled):
            with patch(MODERATE_TEXT, _verdict("harassment")):
                with self.assertRaises(defer.CancelledError):
                    await module._check_and_redact(_job())
        homeserver.clock.advance(1.0)
        cast(AsyncMock, api.create_and_send_event_into_room).assert_not_awaited()
        row = await self._row(module)
        self.assertEqual((row.action, row.outcome), (ACTION_REDACTED, OUTCOME_SKIPPED))

    async def test_a_declined_claim_restores_an_earlier_failure(self) -> None:
        module, api, _hs, _db = self._module()
        cast(AsyncMock, api.create_and_send_event_into_room).side_effect = RuntimeError(
            "send refused"
        )
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job())
        assert module._dispatcher is not None
        with patch.object(
            type(module._dispatcher),
            "actions_permitted",
            new_callable=lambda: property(lambda _self: False),
        ):
            with patch(MODERATE_TEXT, _verdict("harassment")):
                await module._check_and_redact(_job())
        row = await self._row(module)
        self.assertEqual(row.outcome, OUTCOME_FAILED)

    async def test_a_cancelled_confirmation_keeps_the_screen(self) -> None:
        module, _api, homeserver, _db = self._module()
        assert module._checker is not None
        screen = {
            "flagged": True,
            "categories": ["self-harm/intent"],
            "evaluated": True,
        }

        async def _cancelled(text: str) -> Any:
            raise defer.CancelledError()

        with patch.object(module._checker, "check", _cancelled):
            with self.assertRaises(defer.CancelledError):
                await module._decide_screened(_job(), screen, False)
        homeserver.clock.advance(1.0)
        row = await self._row(module)
        self.assertEqual(row.action, ACTION_KEPT)
        self.assertTrue(row.self_harm)

    async def test_a_split_batch_keeps_a_confirmed_self_harm_verdict(
        self,
    ) -> None:
        """#245: a split batch answers one message by a single-text call and
        another positionally. The confirmed self-harm verdict is acted on as
        it stands; only the screened flag is asked again, so a clean second
        answer cannot erase the self-harm finding."""
        module, _api, homeserver, _db = self._module()
        jobs = (_job("$e1", text="i want to hurt myself"), _job("$e2"))
        batch = SimpleNamespace(
            results=[
                {
                    "flagged": True,
                    "categories": ["self-harm/intent"],
                    "evaluated": True,
                },
                {"flagged": True, "categories": ["harassment"], "evaluated": True},
            ],
            confirmed=[True, False],
        )
        asked: List[str] = []

        async def _check_batch(texts: Any) -> Any:
            return batch

        async def _check(text: str) -> Any:
            asked.append(text)
            return {"flagged": False, "categories": [], "evaluated": True}

        with patch.object(module._checker, "check_batch", _check_batch):
            with patch.object(module._checker, "check", _check):
                await module._screen_batch(jobs)
        homeserver.clock.advance(1.0)
        self.assertEqual(asked, [jobs[1].text])
        first = await self._row(module, "$e1")
        self.assertEqual(first.action, ACTION_PRESERVED)
        self.assertTrue(first.self_harm)

    async def test_a_cancelled_batch_hands_on_the_answers_it_did_not_reach(
        self,
    ) -> None:
        module, _api, homeserver, _db = self._module()
        jobs = (_job("$e1"), _job("$e2"), _job("$e3"))
        results = [
            {"flagged": True, "categories": ["harassment"], "evaluated": True},
            {"flagged": True, "categories": ["self-harm/intent"], "evaluated": True},
            {"flagged": False, "categories": [], "evaluated": True},
        ]
        assert module._checker is not None
        batch = SimpleNamespace(results=results, confirmed=[True] * len(results))

        async def _check_batch(texts: Any) -> Any:
            return batch

        async def _decide(job: Any, result: Any) -> None:
            raise defer.CancelledError()

        with patch.object(module._checker, "check_batch", _check_batch):
            with patch.object(module, "_decide", _decide):
                with self.assertRaises(defer.CancelledError):
                    await module._screen_batch(jobs)
        homeserver.clock.advance(1.0)
        second = await self._row(module, "$e2")
        # Confirmed: a verdict about that message alone, so it is preserved.
        # A screened one is recorded and not acted on - see the next test.
        self.assertEqual(second.action, ACTION_PRESERVED)
        self.assertTrue(second.self_harm)
        self.assertIsNone(await module._incidents.get("mod:$e3"))

    async def test_a_cancelled_screen_records_and_does_not_preserve(self) -> None:
        module, api, homeserver, _db = self._module()
        jobs = (_job("$e1"), _job("$e2"))
        results = [
            {"flagged": True, "categories": ["harassment"], "evaluated": True},
            {"flagged": True, "categories": ["self-harm/intent"], "evaluated": True},
        ]
        assert module._checker is not None
        batch = SimpleNamespace(results=results, confirmed=[False] * len(results))

        async def _check_batch(texts: Any) -> Any:
            return batch

        async def _check(text: str) -> Any:
            raise defer.CancelledError()

        with patch.object(module._checker, "check_batch", _check_batch):
            with patch.object(module._checker, "check", _check):
                with self.assertRaises(defer.CancelledError):
                    await module._screen_batch(jobs)
        homeserver.clock.advance(1.0)
        second = await self._row(module, "$e2")
        self.assertEqual(second.action, ACTION_KEPT)
        self.assertTrue(second.self_harm)
        assert module._disposition is not None
        self.assertFalse(
            await module._disposition.is_preserved("$e2"),
            "a screen was acted on",
        )


class TestCreatorsByRoomVersion(unittest.TestCase):
    def test_an_explicit_creator_is_the_creator(self) -> None:
        """Before MSC4289 a room's creator is `content.creator`, which need
        not be the create event's sender. Synapse's rule decides."""
        create = SimpleNamespace(
            content={"creator": TEACHER, "type": "m.space"},
            sender=STUDENT,
            room_version=SimpleNamespace(
                msc4289_creator_power_enabled=False, implicit_room_creator=False
            ),
        )
        state = {
            (CREATE_EVENT_TYPE, ""): create,
            (COURSE_PLAN_EVENT_TYPE, ""): _state_event({"uuid": "plan"}),
            (MEMBER_EVENT_TYPE, TEACHER): _state_event({"membership": "join"}),
            (MEMBER_EVENT_TYPE, STUDENT): _state_event({"membership": "join"}),
        }
        self.assertTrue(is_course_admin_in(state, TEACHER))
        self.assertFalse(is_course_admin_in(state, STUDENT))


class TestAFailedWriteNeverCarriesTheRow(unittest.IsolatedAsyncioTestCase):
    SECRET = "wombat-text-7731"

    async def test_the_drivers_message_is_replaced_by_its_type(self) -> None:
        import sqlite3

        store, homeserver = _store()
        db_pool = homeserver.store.db_pool

        def _refuse(sql: str, args: Any) -> None:
            if sql.lstrip().startswith("INSERT INTO pangea_safety_incidents"):
                raise sqlite3.IntegrityError(f"Failing row contains ({self.SECRET})")

        db_pool.on_statement = _refuse
        with self.assertRaises(Exception) as caught:
            await store.insert(_incident(text=self.SECRET))
        error = caught.exception
        self.assertNotIn(self.SECRET, str(error))
        self.assertNotIn(self.SECRET, repr(error))
        self.assertIsNone(error.__context__)
        self.assertIsNone(error.__cause__)
        self.assertIn("IntegrityError", str(error))

    async def test_a_retryable_failure_is_passed_through_for_synapse(self) -> None:
        import sqlite3

        store, homeserver = _store()

        def _locked(sql: str, args: Any) -> None:
            if sql.lstrip().startswith("INSERT INTO pangea_safety_incidents"):
                raise sqlite3.OperationalError("database is locked")

        homeserver.store.db_pool.on_statement = _locked
        with self.assertRaises(sqlite3.OperationalError):
            await store.insert(_incident())


class TestRoundThreeFindings(Tier2Case):
    async def test_a_rescued_confirmed_self_harm_verdict_is_still_protected(
        self,
    ) -> None:
        module, api, homeserver, _db = self._module()
        jobs = (_job("$e1"), _job("$e2"))
        results = [
            {"flagged": True, "categories": ["harassment"], "evaluated": True},
            {"flagged": True, "categories": ["self-harm/intent"], "evaluated": True},
        ]
        assert module._checker is not None
        batch = SimpleNamespace(results=results, confirmed=[True] * len(results))

        async def _check_batch(texts: Any) -> Any:
            return batch

        async def _decide(job: Any, result: Any) -> None:
            raise defer.CancelledError()

        with patch.object(module._checker, "check_batch", _check_batch):
            with patch.object(module, "_decide", _decide):
                with self.assertRaises(defer.CancelledError):
                    await module._screen_batch(jobs)
        homeserver.clock.advance(1.0)
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job("$e2"))
        cast(AsyncMock, api.create_and_send_event_into_room).assert_not_awaited()
        row = await self._row(module, "$e2")
        self.assertEqual(row.action, ACTION_PRESERVED)
        self.assertTrue(row.self_harm)

    async def test_an_absurd_score_on_a_redaction_still_records_it(self) -> None:
        """An integer too large for a float is an unreadable score, and an
        unreadable score redacts - with its row, like any other."""
        module, api, _hs, _db = self._module()
        with patch(
            MODERATE_TEXT, _verdict("harassment", scores={"harassment": 10**400})
        ):
            await module._check_and_redact(_job())
        cast(AsyncMock, api.create_and_send_event_into_room).assert_awaited_once()
        row = await self._row(module)
        self.assertEqual((row.action, row.outcome), (ACTION_REDACTED, OUTCOME_REMOVED))
        self.assertIsNone(row.top_score)

    async def test_a_suspended_owners_result_survives_the_abandon(self) -> None:
        """Attempt A's result lands while attempt B is provisional, and B is
        then abandoned. B must put back A's RESULT, not A's stale pending."""
        store, _hs = _store()
        await store.upsert_verdict(
            _incident(action=ACTION_REDACTED, outcome=OUTCOME_PENDING, attempt_id="a")
        )
        await store.upsert_verdict(
            _incident(action=ACTION_REDACTED, outcome=OUTCOME_PENDING, attempt_id="b")
        )
        self.assertTrue(
            await store.set_outcome("mod:$e1", OUTCOME_REMOVED, attempt_id="a")
        )
        self.assertTrue(await store.abandon_attempt("mod:$e1", "b"))
        row = await store.get("mod:$e1")
        assert row is not None
        self.assertEqual((row.outcome, row.attempt_id), (OUTCOME_REMOVED, "a"))


class TestHistoricalStateIsReadAsSent(unittest.IsolatedAsyncioTestCase):
    async def _behaviour(self, historical: bool) -> Any:
        from synapse.storage.databases.main.events_worker import EventRedactBehaviour

        from synapse_pangea_chat.moderation import courses as courses_module

        seen: List[Any] = []
        ids = {
            (COURSE_PLAN_EVENT_TYPE, ""): "$plan",
            (SPACE_CHILD, ROOM): "$link",
        }

        async def _ids(_target: str, _filter: Any) -> Dict[Any, str]:
            return ids

        async def _get_events(
            event_ids: List[str], redact_behaviour: Any = EventRedactBehaviour.redact
        ) -> Dict[str, Any]:
            seen.append((tuple(event_ids), redact_behaviour))
            return {}

        homeserver = SimpleNamespace(
            get_storage_controllers=lambda: SimpleNamespace(
                state=SimpleNamespace(
                    get_state_ids_for_event=_ids, get_current_state_ids=_ids
                )
            ),
            get_datastores=lambda: SimpleNamespace(
                main=SimpleNamespace(get_events=_get_events)
            ),
        )
        if historical:
            await courses_module.state_after_event_reader(homeserver)(
                "$e", [(COURSE_PLAN_EVENT_TYPE, "")]
            )
        else:
            await courses_module.current_state_reader(homeserver)("!r", STUDENT)
        return seen

    async def test_a_later_redaction_does_not_rewrite_the_past(self) -> None:
        from synapse.storage.databases.main.events_worker import EventRedactBehaviour

        self.assertEqual(
            await self._behaviour(True),
            [
                (("$plan",), EventRedactBehaviour.as_is),
                (("$link",), EventRedactBehaviour.redact),
            ],
            "only the plan is read as sent; a redacted child link is removed",
        )
        self.assertEqual(
            (await self._behaviour(False))[0][1],
            EventRedactBehaviour.redact,
            "the read endpoint's gate must see the room as it is now",
        )


class TestRoomNames(unittest.IsolatedAsyncioTestCase):
    def _state(self, name: Optional[str], *members: Tuple[str, Optional[str]]) -> Any:
        state: Dict[Any, Any] = {}
        if name is not None:
            state[(NAME_EVENT_TYPE, "")] = _state_event({"name": name})
        for user, display in members:
            content: Dict[str, Any] = {"membership": "join"}
            if display is not None:
                content["displayname"] = display
            state[(MEMBER_EVENT_TYPE, user)] = _state_event(content)
        return state

    def test_the_label_rule(self) -> None:
        self.assertEqual(
            label_from_state(self._state("Week 3 chat"), STUDENT), "Week 3 chat"
        )
        self.assertEqual(
            label_from_state(
                self._state(None, (STUDENT, "Lea"), (TEACHER, "Ms Ortiz")), STUDENT
            ),
            "Direct chat with Ms Ortiz",
        )
        self.assertEqual(
            label_from_state(
                self._state("  ", (STUDENT, None), (TEACHER, None)), STUDENT
            ),
            f"Direct chat with {TEACHER}",
        )
        self.assertIsNone(
            label_from_state(
                self._state(None, (STUDENT, None), (TEACHER, None), (OUTSIDER, None)),
                STUDENT,
            ),
            "a group with no name is not a direct chat",
        )
        self.assertIsNone(
            label_from_state(
                self._state(None, (TEACHER, None), (OUTSIDER, None)), STUDENT
            ),
            "a chat the subject is not in is nobody's direct chat with them",
        )

    async def test_a_verdict_carries_the_name_the_room_had_when_queued(self) -> None:
        world = _classroom()
        world.rename(ROOM, "Before")
        names = world.room_names()
        at = world.position
        world.rename(ROOM, "After")
        self.assertEqual(await names.label(ROOM, STUDENT, at), "Before")
        self.assertEqual(await names.label(ROOM, STUDENT, None), "After")

    async def test_an_unreadable_name_is_none_and_never_a_failure(self) -> None:
        world = _classroom()
        world.name_error = RuntimeError("state unreadable")
        self.assertIsNone(await world.room_names().label(ROOM, STUDENT, None))


class TestPrivateChatMembers(unittest.IsolatedAsyncioTestCase):
    """Only a chat with no name records who was in it; a named one records
    only its name, and a list that was not read is None, never empty."""

    def _state(self, name: Optional[str], *members: str) -> Any:
        state: Dict[Any, Any] = {}
        if name is not None:
            state[(NAME_EVENT_TYPE, "")] = _state_event({"name": name})
        for user in members:
            state[(MEMBER_EVENT_TYPE, user)] = _state_event({"membership": "join"})
        return state

    def test_a_named_chat_records_no_members(self) -> None:
        self.assertEqual(
            snapshot_from_state(self._state("Week 3 chat", STUDENT, TEACHER), STUDENT),
            RoomSnapshot(name="Week 3 chat"),
        )

    def test_a_private_chat_records_its_members_subject_first(self) -> None:
        snap = snapshot_from_state(
            self._state(None, TEACHER, OUTSIDER, STUDENT), STUDENT
        )
        self.assertIsNone(snap.name, "a group of three keeps no direct-chat label")
        self.assertEqual(snap.members, (STUDENT, OUTSIDER, TEACHER))
        self.assertEqual(snap.member_count, 3)

    def test_a_direct_chat_keeps_its_label_and_records_both(self) -> None:
        snap = snapshot_from_state(self._state("  ", STUDENT, TEACHER), STUDENT)
        self.assertEqual(snap.name, f"Direct chat with {TEACHER}")
        self.assertEqual(snap.members, (STUDENT, TEACHER))
        self.assertEqual(snap.member_count, 2)

    def test_only_joined_members_count(self) -> None:
        state = self._state(None, STUDENT, TEACHER)
        state[(MEMBER_EVENT_TYPE, OUTSIDER)] = _state_event({"membership": "leave"})
        self.assertEqual(
            snapshot_from_state(state, STUDENT).members, (STUDENT, TEACHER)
        )

    def test_a_large_chat_is_capped_and_counted(self) -> None:
        others = [f"@u{n:03d}:example.org" for n in range(MAX_MEMBERS + 5)]
        snap = snapshot_from_state(self._state(None, *others, STUDENT), STUDENT)
        assert snap.members is not None
        self.assertEqual(len(snap.members), MAX_MEMBERS)
        self.assertEqual(snap.members[0], STUDENT, "the subject is never cut")
        self.assertEqual(snap.member_count, MAX_MEMBERS + 6)

    def test_no_members_read_is_not_recorded_never_nobody(self) -> None:
        self.assertEqual(snapshot_from_state({}, STUDENT), RoomSnapshot())

    async def test_an_unreadable_room_records_nothing(self) -> None:
        world = _classroom()
        world.name_error = RuntimeError("state unreadable")
        self.assertEqual(
            await world.room_names().snapshot(ROOM, STUDENT, None), RoomSnapshot()
        )

    async def test_members_are_read_at_the_incidents_position(self) -> None:
        world = _classroom()
        names = world.room_names()
        at = world.position
        world.join(OUTSIDER, ROOM)
        self.assertEqual(
            (await names.snapshot(ROOM, STUDENT, at)).members, (STUDENT, TEACHER)
        )
        self.assertEqual(
            (await names.snapshot(ROOM, STUDENT, None)).members,
            (STUDENT, OUTSIDER, TEACHER),
        )

    async def test_a_repeat_verdict_keeps_the_first_list_whole(self) -> None:
        merged = merge_incident(
            _incident(room_members=(STUDENT,), room_member_count=1),
            _incident(room_members=(STUDENT, TEACHER), room_member_count=2),
        )
        self.assertEqual(
            (merged.room_members, merged.room_member_count), ((STUDENT,), 1)
        )
        filled = merge_incident(
            _incident(), _incident(room_members=(STUDENT, TEACHER), room_member_count=2)
        )
        self.assertEqual(
            (filled.room_members, filled.room_member_count), ((STUDENT, TEACHER), 2)
        )

    async def test_a_named_rooms_incident_sends_null_members(self) -> None:
        self.assertIsNone(_incident(room_name="Week 3 chat").to_json()["room_members"])

    async def test_the_members_survive_a_round_trip(self) -> None:
        store, _hs = _store(DbPoolDouble())
        await store.insert(
            _incident(room_members=(STUDENT, TEACHER), room_member_count=2)
        )
        row = await store.get("mod:$e1")
        assert row is not None
        self.assertEqual(
            (row.room_members, row.room_member_count), ((STUDENT, TEACHER), 2)
        )
        await store.insert(_incident(incident_id="mod:$e2", event_id="$e2"))
        legacy = await store.get("mod:$e2")
        assert legacy is not None
        self.assertIsNone(legacy.room_members, "not recorded reads as None")
        self.assertIsNone(legacy.room_member_count)

    async def test_a_table_from_before_the_columns_gains_them(self) -> None:
        db_pool = DbPoolDouble()
        legacy = _CREATE_INCIDENTS_SQL_BEFORE_MEMBERS
        db_pool.connection.execute(legacy)
        store, _hs = _store(db_pool)
        await store.insert(_incident(room_members=(STUDENT,), room_member_count=1))
        row = await store.get("mod:$e1")
        assert row is not None
        self.assertEqual(row.room_members, (STUDENT,))
        # A second process finds the columns there and adds nothing.
        again, _ = _store(db_pool)
        await again.ensure_table()


_CREATE_INCIDENTS_SQL_BEFORE_MEMBERS = """
    CREATE TABLE pangea_safety_incidents (
        incident_id TEXT PRIMARY KEY, source TEXT NOT NULL,
        action TEXT NOT NULL, outcome TEXT, subject_id TEXT, reporter_id TEXT,
        room_id TEXT NOT NULL, event_id TEXT, course_ids TEXT NOT NULL,
        categories TEXT NOT NULL, self_harm BOOLEAN NOT NULL, rule TEXT,
        top_score DOUBLE PRECISION, text TEXT, reason TEXT,
        created_ms BIGINT NOT NULL, updated_ms BIGINT NOT NULL,
        attempt_id TEXT, prior_outcome TEXT, prior_attempt_id TEXT,
        room_name TEXT
    )
"""


class TestTier2RecordsPrivateChatMembers(Tier2Case):
    async def test_a_tier2_verdict_in_a_private_chat_stores_and_sends_members(
        self,
    ) -> None:
        world = _classroom()
        world.join(OUTSIDER, ROOM)
        module, _api, _hs, _db = self._module(world)
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job())
        row = await self._row(module)
        self.assertEqual(row.room_members, (STUDENT, OUTSIDER, TEACHER))
        self.assertEqual(row.room_member_count, 3)
        wire = row.to_json()
        self.assertEqual(wire["room_members"], [STUDENT, OUTSIDER, TEACHER])
        self.assertEqual(wire["room_member_count"], 3)


class TestIncidentsCarryTheRoomName(Tier2Case):
    async def test_tier2_snapshots_the_name_at_the_messages_position(self) -> None:
        world = _classroom()
        world.rename(ROOM, "Debate club")
        module, _api, _hs, _db = self._module(world)
        job = await self._queue(module, _sent_event(world, "you are awful"))
        world.rename(ROOM, "Renamed later")
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(job)
        row = await self._row(module)
        self.assertEqual(row.room_name, "Debate club")
        self.assertEqual(row.to_json()["room_name"], "Debate club")

    async def test_a_block_carries_the_name_and_nul_is_replaced(self) -> None:
        world = _classroom()
        world.rename(ROOM, "Lab\x00 room")
        module, _hs, db_pool = _tier1(world)
        tier1_refusal_code(
            await module.check_event_for_spam(_event(PHONE_TEXT, sender=STUDENT))
        )
        name = db_pool.connection.execute(
            "SELECT room_name FROM pangea_safety_incidents"
        ).fetchone()[0]
        self.assertEqual(name, "Lab\u2400 room")

    async def test_a_name_that_cannot_be_read_does_not_cost_the_redaction(
        self,
    ) -> None:
        world = _classroom()
        world.name_error = RuntimeError("state unreadable")
        module, api, _hs, _db = self._module(world)
        with patch(MODERATE_TEXT, _verdict("harassment")):
            await module._check_and_redact(_job())
        cast(AsyncMock, api.create_and_send_event_into_room).assert_awaited_once()
        row = await self._row(module)
        self.assertIsNone(row.room_name)
        self.assertEqual(row.course_ids, (COURSE_A,))

    async def test_a_repeat_verdict_keeps_the_first_name(self) -> None:
        merged = merge_incident(
            _incident(room_name="First"), _incident(room_name="Second")
        )
        self.assertEqual(merged.room_name, "First")
        filled = merge_incident(_incident(room_name=None), _incident(room_name="Late"))
        self.assertEqual(filled.room_name, "Late")


# ---------------------------------------------------------------------------
# A display name refused as self-harm (name-checks.instructions.md)
# ---------------------------------------------------------------------------


class TestCoursesOfAUser(unittest.IsolatedAsyncioTestCase):
    async def test_every_course_the_user_is_joined_to_and_no_chat(self) -> None:
        world = _classroom()
        world.join(STUDENT, COURSE_B)
        self.assertEqual(
            await world.courses().for_user(STUDENT, world.position),
            (COURSE_A, COURSE_B),
        )

    async def test_a_user_in_no_course_has_no_courses(self) -> None:
        world = _classroom()
        world.room(DM, course=False)
        world.join(OUTSIDER, DM)
        self.assertEqual(await world.courses().for_user(OUTSIDER, world.position), ())

    async def test_a_course_left_is_not_one_of_them(self) -> None:
        world = _classroom()
        world.leave(STUDENT, COURSE_A)
        self.assertEqual(await world.courses().for_user(STUDENT, world.position), ())

    async def test_a_failed_read_raises_rather_than_answering_none(self) -> None:
        world = _classroom()
        world.error = RuntimeError("state down")
        with self.assertRaises(RuntimeError):
            await world.courses().for_user(STUDENT, world.position)


class TestARefusedSelfHarmName(unittest.IsolatedAsyncioTestCase):
    NAME = "quokka-name-7731"

    def _recorder(self, world: CourseWorld) -> Tuple[IncidentRecorder, Any, Any]:
        db_pool = DbPoolDouble()
        store, homeserver = _store(db_pool)
        return IncidentRecorder(homeserver, store, world.courses()), store, homeserver

    async def _written(self, store: IncidentStore) -> List[Incident]:
        return [
            row
            for course in (COURSE_A, COURSE_B)
            for row in await store.for_course(course)
        ]

    async def test_it_reaches_every_course_the_student_is_in(self) -> None:
        world = _classroom()
        world.join(STUDENT, COURSE_B)
        recorder, store, _hs = self._recorder(world)
        recorder.record_refused_name(STUDENT, self.NAME, "refused_score_self_harm")
        await asyncio.sleep(0)
        rows_a = await store.for_course(COURSE_A)
        rows_b = await store.for_course(COURSE_B)
        self.assertEqual(len(rows_a), 1)
        self.assertEqual(rows_a, rows_b, "one incident, filed under both courses")
        row = rows_a[0]
        self.assertTrue(row.incident_id.startswith("name:"))
        self.assertEqual(
            (row.source, row.action, row.subject_id, row.room_id, row.event_id),
            (SOURCE_NAME, ACTION_BLOCKED, STUDENT, None, None),
        )
        self.assertEqual(row.course_ids, (COURSE_A, COURSE_B))
        self.assertEqual((row.self_harm, row.categories), (True, ("self_harm",)))
        self.assertEqual((row.text, row.rule), (self.NAME, "refused_score_self_harm"))
        self.assertIsNone(row.room_name)
        wire = row.to_json()
        self.assertIsNone(wire["room_id"])
        self.assertEqual(wire["source"], "name")

    async def test_the_same_name_the_same_day_is_one_incident(self) -> None:
        """A retried save adds no row; another name, or the next day, does."""
        world = _classroom()
        recorder, store, homeserver = self._recorder(world)
        for _ in range(2):
            recorder.record_refused_name(STUDENT, self.NAME, "refused_score_self_harm")
        await asyncio.sleep(0)
        self.assertEqual(len(await store.for_course(COURSE_A)), 1)
        recorder.record_refused_name(STUDENT, "another", "refused_score_self_harm")
        homeserver.clock.advance(86_400.0)
        recorder.record_refused_name(STUDENT, self.NAME, "refused_score_self_harm")
        await asyncio.sleep(0)
        self.assertEqual(len(await store.for_course(COURSE_A)), 3)

    def test_the_id_never_carries_the_name(self) -> None:
        incident_id = name_incident_id(STUDENT, self.NAME, 0)
        self.assertTrue(incident_id.startswith("name:"))
        self.assertNotIn(self.NAME, incident_id)

    async def test_a_student_in_no_course_reaches_no_course(self) -> None:
        world = _classroom()
        recorder, store, _hs = self._recorder(world)
        recorder.record_refused_name(OUTSIDER, self.NAME, "refused_score_self_harm")
        await asyncio.sleep(0)
        self.assertEqual(await self._written(store), [])

    async def test_a_failed_write_is_retried_with_the_courses_it_resolved(
        self,
    ) -> None:
        world = _classroom()
        recorder, store, homeserver = self._recorder(world)
        homeserver.store.db_pool.error = RuntimeError("down")
        recorder.record_refused_name(STUDENT, self.NAME, "refused_score_self_harm")
        await asyncio.sleep(0)
        world.leave(STUDENT, COURSE_A)
        homeserver.store.db_pool.error = None
        homeserver.clock.advance(1.0)
        rows = await store.for_course(COURSE_A)
        self.assertEqual([r.text for r in rows], [self.NAME])

    async def test_the_name_is_never_logged(self) -> None:
        world = _classroom()
        recorder, _store_, homeserver = self._recorder(world)
        # The write fails, so a retry waits on the clock; end it with the test.
        self.addCleanup(homeserver.clock.stop)
        homeserver.store.db_pool.error = RuntimeError("down")
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("synapse.modules").warning("marker")
            recorder.record_refused_name(STUDENT, self.NAME, "refused_score_self_harm")
            await asyncio.sleep(0)
        self.assertNotIn(self.NAME, "\n".join(logs.output))


class TestAnOldTableAcceptsAnIncidentWithNoChat(unittest.TestCase):
    """A table created while `room_id` was NOT NULL is rebuilt, rows kept."""

    def test_sqlite_rebuild_keeps_every_row(self) -> None:
        db_pool = DbPoolDouble()
        old = _CREATE_INCIDENTS_SQL.replace("room_id TEXT,", "room_id TEXT NOT NULL,")
        connection = db_pool.connection
        connection.execute(old)
        connection.execute(
            "INSERT INTO pangea_safety_incidents (incident_id, source, action,"
            " room_id, course_ids, categories, self_harm, created_ms, updated_ms)"
            " VALUES ('mod:$old', 'moderation', 'kept', ?, '[]', '[]', 0, 1, 1)",
            (ROOM,),
        )
        connection.commit()
        store, _hs = _store(db_pool)
        asyncio.run(store.insert(_incident(incident_id="name:x", room_id=None)))
        rows = connection.execute(
            "SELECT incident_id, room_id FROM pangea_safety_incidents"
            " ORDER BY incident_id"
        ).fetchall()
        self.assertEqual(rows, [("mod:$old", ROOM), ("name:x", None)])
        indexes = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
            " AND tbl_name = 'pangea_safety_incidents'"
        ).fetchall()
        self.assertIn(("pangea_safety_incidents_outcome",), indexes)
