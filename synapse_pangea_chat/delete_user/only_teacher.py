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
from typing import Any, Collection, Dict, List, Set, Tuple

from synapse.storage.database import make_in_list_sql_clause

from synapse_pangea_chat.moderation.courses import COURSE_PLAN_EVENT_TYPE, is_course
from synapse_pangea_chat.room_code.instructor_access import course_admins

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
# released; until then the room still reads her as joined. So the leave is
# held here, (course_id, user_id) -> monotonic deadline, and every later check
# counts her as gone. Long enough for the leave to be stored, after which the
# room's own state says so; a leave that failed after its check only holds
# her co-teacher back until then. In memory, as the lock's holders are: one
# process serves these requests.
DEPARTING: Dict[Tuple[str, str], float] = {}
DEPARTING_SECONDS = 30.0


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
    others = teachers - {user_id} - _departing(course_id)
    store = api._hs.get_datastores().main
    return not others or others <= await deactivated(store, others)


def mark_departing(course_id: str, user_id: str) -> None:
    """Hold an allowed leave of ``course_id`` until it has surely been stored.
    Call under the lock."""
    DEPARTING[(course_id, user_id)] = time.monotonic() + DEPARTING_SECONDS


def _departing(course_id: str) -> Set[str]:
    now = time.monotonic()
    for key in [key for key, deadline in DEPARTING.items() if deadline <= now]:
        del DEPARTING[key]
    return {user for course, user in DEPARTING if course == course_id}
