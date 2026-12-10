"""A managed student's analytics reach a course admin added later
(synapse#447): whoever is a course admin when they join the Protected course
is joined to every managed student's analytics room. The share as a whole,
against a real homeserver, is in ``test_protected_courses_e2e.py``."""

from __future__ import annotations

import unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock

from synapse_pangea_chat.grant_instructor_analytics_access.grant_instructor_analytics_access import (
    InstructorGrant,
)
from synapse_pangea_chat.student_invitations.managed_analytics import (
    ManagedAnalyticsShare,
)
from synapse_pangea_chat.student_invitations.store import GRADUATED, MANAGED

COURSE = "!course:hs"
ADMIN = "@late:hs"
STUDENT = "@student:hs"
GRADUATE = "@graduate:hs"
ROOMS = {STUDENT: "!a-student:hs", GRADUATE: "!a-graduate:hs"}


class _Store:
    def __init__(self) -> None:
        self.records = [
            {"user_id": STUDENT, "status": MANAGED},
            {"user_id": GRADUATE, "status": GRADUATED},
        ]

    async def managed_in_room(self, room_id: str) -> List[Dict[str, Any]]:
        return self.records

    async def managed_record(self, user_id: str, room_id: str) -> Optional[Dict]:
        return next(r for r in self.records if r["user_id"] == user_id)


class _Admins:
    def __init__(self, *admins: str) -> None:
        self.admins = set(admins)

    async def is_course_admin(self, room_id: str, user_id: str) -> bool:
        return user_id in self.admins


class _Grant(InstructorGrant):
    def __init__(self, api: Any) -> None:
        super().__init__(api)
        self.joins: List[Tuple[str, str]] = []

    async def force_join_instructor(
        self,
        mx_analytics_room_id: str,
        instructor_id: str,
        inviter_id: str,
        marks: Optional[Dict[str, Any]] = None,
    ) -> str:
        self.joins.append((mx_analytics_room_id, instructor_id))
        return "joined"


class _Share(ManagedAnalyticsShare):
    async def _student_room(self, room_id: str, user_id: str) -> Optional[str]:
        return ROOMS[user_id]


class AdminJoinedTest(unittest.IsolatedAsyncioTestCase):
    def share(self, admins: _Admins) -> Tuple[ManagedAnalyticsShare, List[Any]]:
        api = MagicMock()
        api.is_mine = lambda user: user.endswith(":hs")
        share = _Share(api, _Store(), admins, lambda *_: None)
        grant = _Grant(api)
        share._grant = grant
        return share, grant.joins

    async def test_an_admin_who_joins_gets_every_managed_students_room(self) -> None:
        share, joins = self.share(_Admins(ADMIN))
        await share.admin_joined(COURSE, ADMIN)
        self.assertEqual(joins, [(ROOMS[STUDENT], ADMIN)])

    async def test_anyone_else_who_joins_gets_nothing(self) -> None:
        share, joins = self.share(_Admins())
        await share.admin_joined(COURSE, "@member:hs")
        await share.admin_joined(COURSE, "@late:elsewhere")
        self.assertEqual(joins, [])


if __name__ == "__main__":
    unittest.main()
