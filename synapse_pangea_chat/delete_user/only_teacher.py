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

from typing import Any, Callable, Collection, List, Mapping, Optional, Set, Tuple

from synapse.storage.database import make_in_list_sql_clause

from synapse_pangea_chat.moderation.courses import (
    COURSE_PLAN_EVENT_TYPE,
    CREATE_EVENT_TYPE,
    POWER_LEVELS_EVENT_TYPE,
    is_course,
    power_level,
)
from synapse_pangea_chat.room_code.instructor_access import (
    course_admins,
    course_admins_in,
)

ONLY_TEACHER_ERRCODE = "PANGEA_ONLY_TEACHER"
ONLY_TEACHER_REASON = "only_teacher"

# Every delete holds this lock from the only-teacher check until the account
# is deactivated, so two co-teachers' deletes run one after the other and the
# second sees the first deactivated. A teacher's leave or step-down of a course
# holds it for its check (``only_teacher_leave``). Synapse's own lock, kept in
# its database, so it holds across workers. Rare: one key for all of them.
DELETE_LOCK_NAME = "pangea_delete_user"
DELETE_LOCK_KEY = "only_teacher"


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
        state = await api.get_room_state(
            room_id,
            event_filter=[
                (COURSE_PLAN_EVENT_TYPE, ""),
                (CREATE_EVENT_TYPE, ""),
                (POWER_LEVELS_EVENT_TYPE, ""),
            ],
        )
        if not is_course(state):
            continue
        # Only teachers at her level count: an owner's level stays listed on
        # the erased account, so the admins left could not delete the course.
        level = power_level(state, user_id)
        if await sole_teacher(
            api,
            room_id,
            user_id,
            counts=lambda other: power_level(state, other) >= level,
        ):
            sole.append(room_id)
    return sole


async def sole_teacher(
    api: Any,
    course_id: str,
    user_id: str,
    after: Optional[Mapping[Tuple[str, str], Any]] = None,
    counts: Optional[Callable[[str], bool]] = None,
) -> bool:
    """Whether ``user_id`` teaches the course ``course_id`` with no other
    active teacher. The caller has checked the room is a course. ``after``
    is the state a change would make, to count the teachers it would leave
    (a teacher handing over in one power-levels change), rather than those
    the room has now; ``user_id`` is then judged a teacher by the caller.
    ``counts``, when given, narrows which other teachers count."""
    if after is not None:
        others = course_admins_in(api, after) - {user_id}
    else:
        teachers = await course_admins(api, course_id)
        if user_id not in teachers:
            return False
        others = teachers - {user_id}
    if counts is not None:
        others = frozenset(other for other in others if counts(other))
    store = api._hs.get_datastores().main
    return not others or others <= await deactivated(store, others)
