"""Per-route request limits for the student invitation, claim link, Canvas,
discussion room and scheduled announcement routes.

Each route reads ``<route>_requests_per_burst`` and
``<route>_burst_duration_seconds`` from the module config. Authenticated
routes count per caller; the public routes count per client IP.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Tuple

# route name -> (requests per burst, burst duration in seconds)
DEFAULT_LIMITS: Dict[str, Tuple[int, int]] = {
    "student_invitations_add": (30, 60),
    "student_invitations_send": (20, 60),
    "student_invitations_schedule": (20, 60),
    "student_invitations_list": (60, 60),
    "student_invitations_revoke": (60, 60),
    "student_invitations_pending_approvals": (60, 60),
    "student_invitations_decide": (60, 60),
    "student_invitations_approve_all": (10, 60),
    "student_invitations_invite_member": (60, 60),
    # choreo calls it once per seat assignment, with the teacher's token.
    "student_invitations_live": (300, 60),
    # S1 open (was confirm; same limit).
    "student_invitations_open": (10, 60),
    # T12, the activity read.
    "student_invitations_events": (60, 60),
    # The managed-account activity read (#799).
    "student_invitations_managed_events": (60, 60),
    # choreo reads it with the student's token on a full gate recompute.
    "student_invitations_mine_joined": (120, 60),
    # Per client IP, and a class signing up together shares its school's IP.
    "student_invitations_hint": (120, 60),
    # The same read for a course's claim link, also per client IP.
    "course_invitations_hint": (120, 60),
    # Protected courses (#799).
    "course_management": (30, 60),
    "course_management_members": (60, 60),
    # The dashboard's count of students who left, read with the Roster and Settings.
    "course_management_left_unseen": (60, 60),
    "course_management_mine": (60, 60),
    # Each call asks the CMS.
    "course_management_verified": (20, 60),
    "course_management_answer": (10, 60),
    "course_management_manage_members": (10, 60),
    "course_management_graduate": (30, 60),
    "course_management_graduation_seen": (10, 60),
    "course_management_move": (10, 60),
    "course_management_suspend": (30, 60),
    # The app reads it with /mine; the choreographer per AI request, cached.
    "course_management_suspension": (120, 60),
    # A suspended student's messages to a course admin or support; Synapse's
    # own message limit applies too.
    "course_management_suspended_message": (10, 60),
    # The dashboard asks once per student, for a whole class at a time.
    "request_analytics_access": (600, 60),
    "deny_analytics_access": (60, 60),
    # A course admin's teacher invitations (email_invite.teacher_invitations),
    # per caller: invite, list and withdraw share it.
    "course_teacher_invitations": (30, 60),
    # Canvas (CONTRACTS C5 L1-L2, C2 T10-T11). The link step may come without
    # a token (a bound ticket), so it counts per client IP.
    "lti_link": (30, 60),
    "lti_connect": (20, 60),
    "lti_course_status": (60, 60),
    "lti_import": (10, 60),
    # Discussion rooms (discussion-room.instructions.md), per caller. A start
    # page polls its preview every few seconds, so previews get their own,
    # larger allowance and never use up joins.
    "discussion_room_place": (10, 60),
    "discussion_room_preview": (30, 60),
    "discussion_room_seat": (20, 60),
    # Scheduled announcements (scheduled_announcements), per course admin: the
    # list, and one allowance shared by add, change, send and delete.
    "scheduled_announcements_read": (60, 60),
    "scheduled_announcements_write": (30, 60),
}


def parse_rate_limits(config: Mapping[str, Any]) -> Dict[str, Tuple[int, int]]:
    limits: Dict[str, Tuple[int, int]] = {}
    for route, (default_burst, default_seconds) in DEFAULT_LIMITS.items():
        values = []
        for suffix, default in (
            ("requests_per_burst", default_burst),
            ("burst_duration_seconds", default_seconds),
        ):
            key = f"{route}_{suffix}"
            value = config.get(key, default)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{key} must be an integer >= 1")
            values.append(value)
        limits[route] = (values[0], values[1])
    return limits


def limit_for(limits: Mapping[str, Tuple[int, int]], route: str) -> Tuple[int, int]:
    return limits.get(route, DEFAULT_LIMITS[route])
