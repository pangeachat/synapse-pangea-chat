"""The managed-account activity ledger (pangeachat/.github#799).

``pangea_managed_account_event`` is append-only, like the invitation ledger
(``events.py``): a row each time an account becomes managed by a course
(written in the same transaction as the managed record, and only when that
record actually starts), has a control changed, or
leaves, is removed or banned, rejoins, graduates or is moved, or is suspended or reinstated. A row holds the course, the student,
who acted (a Matrix id, or ``system``), the action, how the student joined
the course, the time, and a ``detail`` for a control change. A control change
is the course's, not a student's: its row has no student and no join method.
It is read only by a course admin of that course,
on its own route, and never appears in Seats Activity.
"""

from __future__ import annotations

from typing import Any, Optional

from synapse_pangea_chat.joined_via import VIA_CLAIM, VIA_CODE, VIA_INSTRUCTOR
from synapse_pangea_chat.student_invitations.events import new_event_id

MANAGEMENT_STARTED = "management_started"
# Earlier builds asked a course's existing members, and wrote
# ``management_asked`` and ``management_declined`` rows; those stay readable.
# One course-level row (no student, no join method) for each control a course
# admin changes, however many students are managed; ``detail`` names it, e.g.
# ``outside.dms=on``.
CONTROL_CHANGED = "control_changed"
# A managed student's membership: leaving keeps management (#799).
LEFT = "left"
REMOVED = "removed"
BANNED = "banned"
REJOINED = "rejoined"
# Management ends: a course admin graduates the student, or the team moves
# it to another course (``detail`` names it, ``to <room>`` or ``from <room>``).
GRADUATION = "graduated"
MOVED = "moved"
# A course admin suspends or reinstates a managed student's account
# (pangeachat/.github#1054, ``suspension.py``); graduating from the last
# managing course ends it, a ``reinstated`` row with ``detail`` "graduated".
SUSPENDED = "suspended"
REINSTATED = "reinstated"
MANAGED_ACTIONS = frozenset(
    {
        MANAGEMENT_STARTED,
        CONTROL_CHANGED,
        LEFT,
        REMOVED,
        BANNED,
        REJOINED,
        GRADUATION,
        MOVED,
        SUSPENDED,
        REINSTATED,
    }
)

# How the student joined: the claim's own method (``joined_via`` on the
# invitation row), the module path that named the join (``joined_via.py``),
# an approved request or another invitation, or ``unknown``.
VIA_EMAIL = "email"
VIA_GRANT = "grant"
VIA_CANVAS = "canvas"
VIA_REQUEST = "request"
VIA_INVITE = "invite"
VIA_UNKNOWN = "unknown"
# A tuple, not a set: a mark read from an event can be any JSON, and looking up
# an object or a list in a set raises.
VIAS = (
    VIA_EMAIL,
    VIA_GRANT,
    VIA_CANVAS,
    VIA_REQUEST,
    VIA_INVITE,
    VIA_UNKNOWN,
    VIA_CODE,
    VIA_CLAIM,
    VIA_INSTRUCTOR,
)

MANAGED_EVENT_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS pangea_managed_account_event (
        event_id TEXT PRIMARY KEY,
        room_id TEXT NOT NULL,
        user_id TEXT,
        actor TEXT NOT NULL,
        action TEXT NOT NULL,
        via TEXT,
        ts_ms BIGINT NOT NULL,
        detail TEXT)""",
    """CREATE INDEX IF NOT EXISTS pangea_managed_account_event_room
        ON pangea_managed_account_event (room_id, ts_ms, event_id)""",
)


def record_managed_event(
    txn: Any,
    *,
    room_id: str,
    user_id: Optional[str],
    actor: str,
    action: str,
    via: Optional[str],
    now_ms: int,
    detail: Optional[str] = None,
) -> str:
    """Append one event inside the caller's transaction; returns its id. A
    control change has no student and no join method; every other row has
    both."""
    if action not in MANAGED_ACTIONS:
        raise ValueError("unknown managed-account event action")
    course_level = action == CONTROL_CHANGED
    if (user_id is None) != course_level or (via is None) != course_level:
        raise ValueError(
            "a control change has no student and no join method; every other"
            " row has both"
        )
    if via is not None and via not in VIAS:
        raise ValueError("unknown managed-account join method")
    event_id = new_event_id()
    txn.execute(
        "INSERT INTO pangea_managed_account_event"
        " (event_id, room_id, user_id, actor, action, via, ts_ms, detail)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (event_id, room_id, user_id, actor, action, via, now_ms, detail),
    )
    return event_id
