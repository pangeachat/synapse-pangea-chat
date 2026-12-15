"""The only teacher of a course cannot delete her account (#464), nor leave
the course (#466, ``only_teacher_leave``).

A course is a room carrying a course plan (``moderation.courses.is_course``);
its teachers are its joined, local, non-bot members at power level 100
(``room_code.instructor_access.course_admins``). A deactivated account is not
a teacher: Synapse parts a deactivated user from her rooms in the background,
so she can still read as joined for a while after her delete. Whether an
account is deactivated is read from the database, never Synapse's cache: on
another worker the cached answer can trail a delete that just finished.
"""

from __future__ import annotations

import time
import weakref
from typing import Any, Collection, List, Set

from synapse.storage.database import make_in_list_sql_clause

from synapse_pangea_chat.moderation.courses import COURSE_PLAN_EVENT_TYPE, is_course
from synapse_pangea_chat.room_code.instructor_access import course_admins
from synapse_pangea_chat.schema_lock import lock_schema

ONLY_TEACHER_ERRCODE = "PANGEA_ONLY_TEACHER"
ONLY_TEACHER_REASON = "only_teacher"

# Every delete holds this lock from the only-teacher check until the account
# is deactivated, and every teacher's leave of a course holds it for its check,
# so two co-teachers leaving or deleting run one after the other and the
# second sees the first gone. Synapse's own lock, kept in its database, so it
# holds across workers. Deletes and teacher leaves are rare: one key for all.
DELETE_LOCK_NAME = "pangea_delete_user"
DELETE_LOCK_KEY = "only_teacher"

# A teacher's leave allowed under the lock is stored only after the lock is
# released, and until then the room still reads her as joined. So the leave
# is held in the table pangea_departing_teacher, and every later check, on any
# worker, counts her as gone until the leave's event is in Synapse's events
# table, from when the room's own state answers (and one who came back counts
# again). A leave that fails after its check (rare: no later rule refuses a
# teacher's leave) is never stored, so a hold also ends at a deadline, five
# minutes, far longer than storing an event takes; until then her co-teacher
# is held back, which errs on the safe side.
DEPARTING_MS = 5 * 60 * 1000
# The databases whose table this process has made.
_departing_table_ready: "weakref.WeakSet[Any]" = weakref.WeakSet()


class OnlyTeacherRefused(Exception):
    """The delete is refused: ``course_ids`` have no other teacher."""

    def __init__(self, user_id: str, course_ids: List[str]) -> None:
        super().__init__(f"{user_id} is the only teacher of {', '.join(course_ids)}")
        self.user_id = user_id
        self.course_ids = course_ids


async def deactivated(store: Any, user_ids: Collection[str]) -> Set[str]:
    """Which of ``user_ids`` are deactivated, read fresh from the database."""

    def _read(txn: Any) -> Set[str]:
        # Portable across PostgreSQL and SQLite, as Synapse's own queries are.
        clause, args = make_in_list_sql_clause(
            txn.database_engine, "name", list(user_ids)
        )
        txn.execute(f"SELECT name FROM users WHERE deactivated = 1 AND {clause}", args)
        return {row[0] for row in txn.fetchall()}

    if not user_ids:
        return set()
    return await store.db_pool.runInteraction("pangea_delete_user_deactivated", _read)


async def courses_only_taught_by(api: Any, user_id: str) -> List[str]:
    """The courses ``user_id`` teaches with no other active teacher, sorted."""
    store = api._hs.get_datastores().main
    if await deactivated(store, [user_id]):
        # Already deactivated, so no longer anyone's teacher: a repeated
        # delete goes ahead as before.
        return []
    sole: List[str] = []
    for room_id in sorted(await store.get_rooms_for_user(user_id)):
        plan = await api.get_room_state(
            room_id, event_filter=[(COURSE_PLAN_EVENT_TYPE, "")]
        )
        if not is_course(plan):
            continue
        if await sole_teacher(api, room_id, user_id):
            sole.append(room_id)
    return sole


async def sole_teacher(api: Any, course_id: str, user_id: str) -> bool:
    """Whether ``user_id`` teaches the course ``course_id`` with no other
    active teacher. The caller has checked the room is a course."""
    teachers = await course_admins(api, course_id)
    if user_id not in teachers:
        return False
    store = api._hs.get_datastores().main
    others = teachers - {user_id} - await departing(store, course_id)
    return not others or others <= await deactivated(store, others)


async def mark_departing(
    store: Any, course_id: str, user_id: str, event_id: str
) -> None:
    """Hold the allowed leave ``event_id`` of ``course_id`` until it is
    stored. Call under the lock."""
    until_ms = _now_ms() + DEPARTING_MS

    def _write(txn: Any) -> None:
        txn.execute(
            "DELETE FROM pangea_departing_teacher WHERE until_ms <= ?"
            " OR (room_id = ? AND user_id = ?)",
            (_now_ms(), course_id, user_id),
        )
        txn.execute(
            "INSERT INTO pangea_departing_teacher"
            " (room_id, user_id, event_id, until_ms) VALUES (?, ?, ?, ?)",
            (course_id, user_id, event_id, until_ms),
        )

    await _ensure_departing_table(store)
    await store.db_pool.runInteraction("pangea_mark_departing_teacher", _write)


async def departing(store: Any, course_id: str) -> Set[str]:
    """The teachers of ``course_id`` whose allowed leave is not stored yet."""

    def _read(txn: Any) -> Set[str]:
        txn.execute(
            "SELECT d.user_id FROM pangea_departing_teacher d"
            " WHERE d.room_id = ? AND d.until_ms > ? AND NOT EXISTS"
            " (SELECT 1 FROM events e WHERE e.event_id = d.event_id)",
            (course_id, _now_ms()),
        )
        return {row[0] for row in txn.fetchall()}

    await _ensure_departing_table(store)
    return await store.db_pool.runInteraction("pangea_departing_teachers", _read)


async def _ensure_departing_table(store: Any) -> None:
    if store.db_pool in _departing_table_ready:
        return

    def _create(txn: Any) -> None:
        lock_schema(txn)
        txn.execute(
            """
            CREATE TABLE IF NOT EXISTS pangea_departing_teacher (
                room_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                until_ms BIGINT NOT NULL,
                PRIMARY KEY (room_id, user_id)
            )
            """
        )

    await store.db_pool.runInteraction("pangea_departing_teacher_schema", _create)
    _departing_table_ready.add(store.db_pool)


def _now_ms() -> int:
    # Wall time, not monotonic: the deadline is read by other processes.
    return int(time.time() * 1000)
