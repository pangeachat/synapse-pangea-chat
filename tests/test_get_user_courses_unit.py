from __future__ import annotations

import unittest
from typing import Any, Dict, List, Tuple

from synapse_pangea_chat.user_activity.get_user_courses import get_user_courses

USER_ID = "@learner:my.domain.name"
COURSE_ID = "!course:my.domain.name"


class _FakeDbPool:
    def __init__(self, responses: Dict[str, List[Tuple[Any, ...]]]) -> None:
        self.calls: List[Tuple[str, str, Tuple[Any, ...]]] = []
        self._responses = responses

    async def execute(self, desc: str, query: str, *args: Any) -> List[Tuple[Any, ...]]:
        self.calls.append((desc, query, args))
        return self._responses.get(desc, [])


class _FakeRoomStore:
    def __init__(self, responses: Dict[str, List[Tuple[Any, ...]]]) -> None:
        self.db_pool = _FakeDbPool(responses)


class TestGetUserCourses(unittest.IsolatedAsyncioTestCase):
    async def test_membership_is_read_from_the_current_member_event(self) -> None:
        """`room_memberships` holds every membership event a user ever had, so
        a join row alone also matches a course they have left. The query has to
        tie the row to the room's current state. The end-to-end test
        `test_user_courses_leaves_out_a_course_the_user_left` proves the
        behaviour on a real database; this keeps the join from being dropped."""
        store = _FakeRoomStore({})
        await get_user_courses(store, USER_ID)  # type: ignore[arg-type]
        desc, query, args = store.db_pool.calls[0]
        self.assertEqual(desc, "get_user_courses_memberships")
        normalized = " ".join(query.split())
        self.assertIn(
            "INNER JOIN current_state_events cse_member "
            "ON cse_member.event_id = rm.event_id",
            normalized,
        )
        self.assertIn("rm.membership = 'join'", normalized)
        self.assertEqual(args[0], USER_ID)

    async def test_a_user_in_no_course_gets_an_empty_page(self) -> None:
        store = _FakeRoomStore({})
        result = await get_user_courses(store, USER_ID)  # type: ignore[arg-type]
        self.assertEqual(
            result,
            {
                "user_id": USER_ID,
                "docs": [],
                "page": 1,
                "limit": 50,
                "totalDocs": 0,
                "maxPage": 1,
            },
        )
        self.assertEqual(len(store.db_pool.calls), 1)

    async def test_a_joined_course_is_listed_with_its_name(self) -> None:
        store = _FakeRoomStore(
            {
                "get_user_courses_memberships": [(COURSE_ID,)],
                "get_user_courses_state_events": [
                    (COURSE_ID, "pangea.course_plan", "", '{"content": {"uuid": "q"}}')
                ],
                "get_user_courses_room_names": [
                    (COURSE_ID, '{"content": {"name": "Spanish 101"}}')
                ],
                "get_user_courses_last_msg": [(COURSE_ID, 1700000000000)],
            }
        )
        result = await get_user_courses(store, USER_ID)  # type: ignore[arg-type]
        self.assertEqual(result["totalDocs"], 1)
        self.assertEqual(
            result["docs"],
            [
                {
                    "room_id": COURSE_ID,
                    "room_name": "Spanish 101",
                    "is_course": True,
                    "is_activity": False,
                    "activity_id": None,
                    "parent_course_room_id": None,
                    "most_recent_activity_ts": 1700000000000,
                }
            ],
        )
