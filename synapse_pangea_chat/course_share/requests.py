"""Asking for a student's analytics, for one course (#491), served as the
student invitation routes are:

* ``POST …/request_analytics_access`` (course admin), ``{"mx_course_id",
  "mx_student_id"}``: ``{"status": "requested"}``, asked before or not, or
  ``"shared"`` when the student shares with the course already. 404 for
  someone who is not its student, or has no analytics room for its language.
  A teacher the student has blocked gets the 403 of anyone who may not ask.
* ``POST …/deny_analytics_access`` (the student), ``{"mx_course_id",
  "mx_analytics_room_id"}``: ``{}``. 404 for a room that is not their own.

Allow is ``grant_instructor_analytics_access``."""

from __future__ import annotations

from typing import Any, Dict

from synapse.types import UserID

from synapse_pangea_chat.course_share.share import (
    NO_ROOM,
    NOT_A_STUDENT,
    REFUSED,
    CourseShare,
)
from synapse_pangea_chat.student_invitations.api import (
    FORBIDDEN,
    NOT_FOUND,
    Result,
    valid_room_id,
)

_BAD_IDS: Result = (
    400,
    {"error": "A Matrix id is missing or malformed", "errcode": "M_INVALID_PARAM"},
)
_CANNOT_ASK: Dict[str, Dict[str, Any]] = {
    NOT_A_STUDENT: {
        "error": "Not a student of the course",
        "errcode": "ORG.PANGEA.NOT_A_STUDENT",
    },
    NO_ROOM: {
        "error": "No analytics room for the course's language",
        "errcode": "ORG.PANGEA.NO_ANALYTICS_ROOM",
    },
}


class AnalyticsRequests:
    def __init__(self, admins: Any, share: CourseShare) -> None:
        self._admins = admins
        self._share = share

    async def ask(self, caller: str, body: Any) -> Result:
        body = body if isinstance(body, dict) else {}
        course = valid_room_id(body.get("mx_course_id"))
        student = body.get("mx_student_id")
        if (
            course is None
            or not isinstance(student, str)
            or not UserID.is_valid(student)
        ):
            return _BAD_IDS
        if not await self._admins.is_course_admin(course, caller):
            return 403, FORBIDDEN
        answer = await self._share.ask(course, student, caller)
        if answer == REFUSED:
            return 403, FORBIDDEN
        if answer in _CANNOT_ASK:
            return 404, _CANNOT_ASK[answer]
        return 200, {"status": answer}

    async def deny(self, caller: str, body: Any) -> Result:
        body = body if isinstance(body, dict) else {}
        course = valid_room_id(body.get("mx_course_id"))
        room_id = valid_room_id(body.get("mx_analytics_room_id"))
        if course is None or room_id is None:
            return _BAD_IDS
        if not await self._share.denied(course, room_id, caller):
            return 404, NOT_FOUND
        return 200, {}
