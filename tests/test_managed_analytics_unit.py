"""A managed student's analytics reach a course admin added later
(synapse#447): whoever is a course admin when they join the Protected course
is joined to every managed student's analytics room. The share as a whole,
against a real homeserver, is in ``test_protected_courses_e2e.py``."""

from __future__ import annotations

import unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock, patch

from synapse.api.errors import Codes, SynapseError

from synapse_pangea_chat.grant_instructor_analytics_access.grant_instructor_analytics_access import (
    InstructorGrant,
)
from synapse_pangea_chat.student_invitations import report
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
    def __init__(self, api: Any, fails: Optional[BaseException] = None) -> None:
        super().__init__(api)
        self.joins: List[Tuple[str, str]] = []
        self.fails = fails

    async def force_join_instructor(
        self,
        mx_analytics_room_id: str,
        instructor_id: str,
        inviter_id: str,
        marks: Optional[Dict[str, Any]] = None,
    ) -> str:
        if self.fails is not None:
            raise self.fails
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


class NewAdminFailureReportTest(unittest.IsolatedAsyncioTestCase):
    """SYNAPSE-F3: a failed force-join of a new admin reached Sentry as
    ``RuntimeError`` with its cause gone. The report keeps the real type and,
    for a Matrix error, its status and errcode, with no ids in the title."""

    async def new_admin_fails(self, error: BaseException) -> MagicMock:
        api = MagicMock()
        api.is_mine = lambda user: user.endswith(":hs")
        share = _Share(api, _Store(), _Admins(ADMIN), lambda *_: None)
        share._grant = _Grant(api, fails=error)
        event = MagicMock(room_id=COURSE, unsigned={}, content={"users": {ADMIN: 100}})
        with (
            patch.object(report, "sentry_sdk") as sentry,
            self.assertLogs(report.logger, "WARNING"),
        ):
            await share.new_admins(event)
        return sentry

    async def test_a_matrix_error_keeps_its_type_status_and_errcode(self) -> None:
        sentry = await self.new_admin_fails(
            SynapseError(403, "refused @late:hs", Codes.FORBIDDEN)
        )
        sentry.capture_message.assert_called_once()
        call = sentry.capture_message.call_args
        self.assertEqual(call.args, ("managed analytics share failed (SynapseError)",))
        self.assertEqual(
            call.kwargs["tags"], {"http_status": "403", "errcode": "M_FORBIDDEN"}
        )
        self.assertNotIn("@late:hs", call.args[0])

    async def test_any_other_error_keeps_its_type(self) -> None:
        sentry = await self.new_admin_fails(KeyError("x"))
        sentry.capture_message.assert_called_once()
        call = sentry.capture_message.call_args
        self.assertEqual(call.args, ("managed analytics share failed (KeyError)",))
        self.assertEqual(call.kwargs["tags"], {})


if __name__ == "__main__":
    unittest.main()
