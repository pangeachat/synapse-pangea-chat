"""The module's student invitation tables and every write to them.

The tables (SPEC §6):

- ``pangea_seat_invitation``: one row per (course, canonical email). States
  ``invited`` -> ``joined`` (claimed by one account) -> ``left`` (that account
  left, or was removed from, the course); ``revoked`` by a course admin. A
  ``revoked`` or ``left`` row is reset to ``invited`` when the email is added
  again. The ``lti_*`` columns hold the Canvas identity of an imported row.
  ``send_at_ms`` is set on a row whose email waits for a later time; only
  ``invited`` rows with one are due, and ``scheduled_send`` sends them.
- ``pangea_invitation_ack``: the **request** table (seats amendment
  2026-10-10). A request is written only when an account opens an invitation
  whose address it does not have verified; it carries the teacher's decision
  (null, granted, denied). A verified match claims with no request.
- ``pangea_managed_account``: written by every claim, and by a join of a
  Protected course (``protected.py``), with how and when the student joined.
  ``status`` is ``managed``, or ``asked``/``declined`` for a member who was
  in a course before it became Protected; ``graduated`` (by whom, when, and
  when the student saw it) or ``moved`` by the team once management ended
  (``graduation.py``). A deleted course's unanswered ``asked`` ones are
  deleted. Nothing here deletes another: management ends only when a
  course admin graduates the student, or the team moves it (managed-accounts doc;
  pangeachat/.github#799), so leaving, removal, a ban, a withdrawn invitation
  and promotion to admin keep it.
- ``pangea_seat_invitation_event``: the append-only activity ledger
  (``events.py``), written in the same transaction as each change.
- ``pangea_managed_account_event``: the append-only managed-account ledger
  (``managed_events.py``), written with each managed record inserted.
- ``pangea_managed_suspension``: a managed account a course suspended
  (``suspension.py``), one row per account, deleted when reinstated.

Every write that decides a claim locks the invitation row first (a no-op
``UPDATE``), so on Postgres's repeatable-read transactions a concurrent change
to the same row aborts one side, which Synapse retries against the new state.
Two partial unique indexes back the rules no lock can see across rows: one
joined invitation per (course, account) and one Canvas identity per course.

Emails never leave this file in a log line or an exception message.
"""

from __future__ import annotations

from typing import (
    Any,
    Callable,
    Collection,
    Dict,
    Iterable,
    List,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)

from synapse.storage.engines import PostgresEngine

from synapse_pangea_chat.schema_lock import lock_schema
from synapse_pangea_chat.student_invitations.events import (
    CANVAS_ROSTER_IMPORTED,
    EVENT_SCHEMA,
    INVITATION_CLAIMED,
    INVITATION_WITHDRAWN,
    INVITE_RESENT,
    INVITE_SCHEDULED,
    INVITE_SENT,
    REQUEST_DENIED,
    REQUEST_GRANTED,
    REQUEST_MADE,
    STUDENT_LEFT,
    STUDENTS_ADDED,
    SYSTEM,
    record_event,
)
from synapse_pangea_chat.student_invitations.managed_events import (
    CONTROL_CHANGED,
    GRADUATION,
    MANAGED_EVENT_SCHEMA,
    MANAGEMENT_ASKED,
    MANAGEMENT_DECLINED,
    MANAGEMENT_STARTED,
    MOVED,
    REINSTATED,
    REMOVED,
    SUSPENDED,
    VIA_CANVAS,
    VIA_EMAIL,
    VIA_GRANT,
    VIA_UNKNOWN,
    record_managed_event,
)
from synapse_pangea_chat.student_invitations.managed_events import (
    LEFT as MANAGED_LEFT,
)

STATE_INVITED = "invited"
STATE_JOINED = "joined"
STATE_LEFT = "left"
STATE_REVOKED = "revoked"
LIVE_STATES = (STATE_INVITED, STATE_JOINED)

DECISION_GRANTED = "granted"
DECISION_DENIED = "denied"

SCHEMA = (
    (
        """CREATE TABLE IF NOT EXISTS pangea_seat_invitation (
        id TEXT PRIMARY KEY,
        course_room_id TEXT NOT NULL,
        email_key TEXT NOT NULL,
        email TEXT,
        state TEXT NOT NULL,
        source TEXT NOT NULL,
        invited_by TEXT NOT NULL,
        claimant TEXT,
        send_count BIGINT NOT NULL DEFAULT 0,
        last_sent_at_ms BIGINT,
        created_at_ms BIGINT NOT NULL,
        joined_at_ms BIGINT,
        lti_issuer TEXT,
        lti_context_id TEXT,
        lti_user_id TEXT,
        member_user_id TEXT,
        send_at_ms BIGINT,
        first_due_ms BIGINT,
        joined_via TEXT,
        UNIQUE (course_room_id, email_key))""",
        """CREATE UNIQUE INDEX IF NOT EXISTS pangea_seat_invitation_one_joined
        ON pangea_seat_invitation (course_room_id, claimant)
        WHERE state = 'joined'""",
        """CREATE UNIQUE INDEX IF NOT EXISTS pangea_seat_invitation_lti_identity
        ON pangea_seat_invitation (course_room_id, lti_issuer, lti_user_id)
        WHERE lti_user_id IS NOT NULL""",
        """CREATE INDEX IF NOT EXISTS pangea_seat_invitation_claimant
        ON pangea_seat_invitation (claimant)""",
        """CREATE INDEX IF NOT EXISTS pangea_seat_invitation_email_key
        ON pangea_seat_invitation (email_key)""",
        """CREATE TABLE IF NOT EXISTS pangea_invitation_ack (
        invitation_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        requested_at_ms BIGINT NOT NULL,
        decision TEXT,
        consented_ms BIGINT,
        PRIMARY KEY (invitation_id, user_id))""",
        """CREATE INDEX IF NOT EXISTS pangea_invitation_ack_user
        ON pangea_invitation_ack (user_id)""",
        """CREATE TABLE IF NOT EXISTS pangea_managed_account (
        user_id TEXT NOT NULL,
        course_room_id TEXT NOT NULL,
        created_at_ms BIGINT NOT NULL,
        status TEXT NOT NULL DEFAULT 'managed',
        joined_via TEXT,
        joined_at_ms BIGINT,
        graduated_by TEXT,
        graduated_at_ms BIGINT,
        graduation_seen_ms BIGINT,
        PRIMARY KEY (user_id, course_room_id))""",
        # A managed account a course admin suspended, by which course, who
        # and when (``suspension.py``). Synapse's own ``users.suspended``
        # flag enforces it; this row says the suspension is a course's, so
        # only a course reinstates it and graduation can end it.
        """CREATE TABLE IF NOT EXISTS pangea_managed_suspension (
        user_id TEXT PRIMARY KEY,
        course_room_id TEXT NOT NULL,
        actor TEXT NOT NULL,
        suspended_at_ms BIGINT NOT NULL)""",
    )
    + EVENT_SCHEMA
    + MANAGED_EVENT_SCHEMA
)

COLUMNS = (
    "id",
    "course_room_id",
    "email_key",
    "email",
    "state",
    "source",
    "invited_by",
    "claimant",
    "send_count",
    "last_sent_at_ms",
    "created_at_ms",
    "joined_at_ms",
    "lti_issuer",
    "lti_context_id",
    "lti_user_id",
    "member_user_id",
    "send_at_ms",
    "first_due_ms",
    "joined_via",
)
_SELECT = "SELECT " + ", ".join(COLUMNS) + " FROM pangea_seat_invitation "
REQUEST_COLUMNS = (
    "invitation_id",
    "user_id",
    "requested_at_ms",
    "decision",
    "consented_ms",
)
_REQUEST_SELECT = (
    "SELECT invitation_id, user_id, requested_at_ms, decision, consented_ms"
    " FROM pangea_invitation_ack "
)
# T12's field names for the event columns (event_id, ts_ms, actor, action,
# invitation_id, count).
EVENT_COLUMNS = ("event_id", "time_ms", "actor", "action", "target", "count")
MANAGED_EVENT_COLUMNS = (
    "event_id",
    "time_ms",
    "user_id",
    "actor",
    "action",
    "via",
    "detail",
)
RECORD_COLUMNS = (
    "user_id",
    "course_room_id",
    "created_at_ms",
    "status",
    "joined_via",
    "joined_at_ms",
    "graduated_by",
    "graduated_at_ms",
)
_RECORD_SELECT = "SELECT " + ", ".join(RECORD_COLUMNS) + " FROM pangea_managed_account "
MANAGED = "managed"
ASKED = "asked"
DECLINED = "declined"
GRADUATED = "graduated"
EVENTS_PAGE = 100
# ``set_suspended`` outcomes.
SUSPENDED_NOW = "suspended"
REINSTATED_NOW = "reinstated"
UNCHANGED = "unchanged"
NOT_MANAGED = "not_managed"
BY_PANGEA = "by_pangea"


class SuspensionFlag(Protocol):
    """Synapse's ``users.suspended``, read and written inside a module
    transaction (``suspension.py``)."""

    def read_txn(self, txn: Any, user_id: str) -> bool: ...

    def set_txn(self, txn: Any, user_id: str, suspended: bool) -> None: ...


# (lti_issuer, lti_context_id, lti_user_id): a Canvas identity.
CanvasIdentity = Tuple[str, str, str]
# Called inside a transaction that may have changed these users' managed
# records (``watch_managed``).
ManagedWatcher = Callable[[Any, Sequence[str]], None]

SOURCE_CANVAS = "canvas"
# A concurrent import can beat this one to a row once per learner it shares;
# each retry re-reads, so a few attempts always converge.
IMPORT_ATTEMPTS = 3

# Claim outcomes (claim_txn and StudentClaims.claim).
CLAIMED = "claimed"
NOT_LIVE = "not_live"
NOT_ELIGIBLE = "not_eligible"
ALREADY_CLAIMED_IN_COURSE = "already_claimed_in_course"


def _row(raw: Optional[Sequence[Any]]) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None
    return dict(zip(COLUMNS, raw))


def _request(raw: Optional[Sequence[Any]]) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None
    return dict(zip(REQUEST_COLUMNS, raw))


def canvas_match(row: Dict[str, Any], identity: Optional[CanvasIdentity]) -> bool:
    """True when the row was imported with exactly this Canvas identity."""
    if identity is None or row["lti_user_id"] is None:
        return False
    return (row["lti_issuer"], row["lti_context_id"], row["lti_user_id"]) == identity


def is_integrity_error(error: BaseException) -> bool:
    """A unique-index violation, from psycopg2 or sqlite alike."""
    return any(cls.__name__ == "IntegrityError" for cls in type(error).__mro__)


def _lock(txn: Any, invitation_id: str) -> None:
    # A no-op write takes the row lock: a concurrent writer of the same row
    # then fails serialisation and Synapse retries it on the new state.
    txn.execute(
        "UPDATE pangea_seat_invitation SET state = state WHERE id = ?",
        (invitation_id,),
    )


def _select_one(txn: Any, where: str, args: Tuple[Any, ...]) -> Optional[Dict]:
    txn.execute(_SELECT + where, args)
    return _row(txn.fetchone())


def _joined_in_course(txn: Any, room_id: str, user_id: str) -> Optional[Dict]:
    return _select_one(
        txn,
        "WHERE course_room_id = ? AND claimant = ? AND state = 'joined'",
        (room_id, user_id),
    )


class StudentInvitationStore:
    def __init__(self, homeserver: Any) -> None:
        self.db = homeserver.get_datastores().main.db_pool
        self._ready = False
        self._managed_watchers: List[ManagedWatcher] = []

    def watch_managed(self, watcher: ManagedWatcher) -> None:
        """Call ``watcher(txn, user_ids)`` inside every transaction that may
        change whether a ``pangea_managed_account`` record manages those users,
        so a cache of who is managed is dropped with the write itself, never
        apart from it (``controls.py``). Every such write is in this file."""
        self._managed_watchers.append(watcher)

    def _managed_changed(self, txn: Any, user_ids: Sequence[str]) -> None:
        if not user_ids:
            return
        for watcher in self._managed_watchers:
            watcher(txn, user_ids)

    async def ensure(self) -> None:
        if self._ready:
            return

        def create(txn: Any) -> None:
            lock_schema(txn)
            for sql in SCHEMA:
                txn.execute(sql)
            migrate(txn)

        await self.db.runInteraction("pangea_seat_invitation_schema", create)
        self._ready = True

    # --- reads ---

    async def get(self, invitation_id: str) -> Optional[Dict[str, Any]]:
        await self.ensure()

        def select(txn: Any) -> Optional[Dict]:
            return _select_one(txn, "WHERE id = ?", (invitation_id,))

        return await self.db.runInteraction("pangea_seat_invitation_get", select)

    async def in_room(
        self, room_id: str, invitation_id: str
    ) -> Optional[Dict[str, Any]]:
        row = await self.get(invitation_id)
        if row is None or row["course_room_id"] != room_id:
            return None
        return row

    async def list_room(self, room_id: str) -> List[Dict[str, Any]]:
        await self.ensure()

        def select(txn: Any) -> List[Dict]:
            txn.execute(
                _SELECT + "WHERE course_room_id = ? ORDER BY created_at_ms, id",
                (room_id,),
            )
            return [r for r in (_row(x) for x in txn.fetchall()) if r is not None]

        return await self.db.runInteraction("pangea_seat_invitation_list", select)

    async def joined_by(self, user_id: str) -> List[Dict[str, Any]]:
        await self.ensure()

        def select(txn: Any) -> List[Dict]:
            txn.execute(
                _SELECT
                + "WHERE claimant = ? AND state = 'joined' ORDER BY joined_at_ms, id",
                (user_id,),
            )
            return [r for r in (_row(x) for x in txn.fetchall()) if r is not None]

        return await self.db.runInteraction("pangea_seat_invitation_joined", select)

    async def joined_in_course(
        self, room_id: str, user_id: str
    ) -> Optional[Dict[str, Any]]:
        await self.ensure()

        def select(txn: Any) -> Optional[Dict]:
            return _joined_in_course(txn, room_id, user_id)

        return await self.db.runInteraction(
            "pangea_seat_invitation_joined_in_course", select
        )

    async def invited_for_keys(self, email_keys: Iterable[str]) -> List[Dict]:
        """``invited`` rows, in any course, whose email key is one of these."""
        keys = sorted(set(email_keys))
        if not keys:
            return []
        await self.ensure()

        def select(txn: Any) -> List[Dict]:
            rows: List[Dict] = []
            for key in keys:
                txn.execute(
                    _SELECT + "WHERE state = 'invited' AND email_key = ?", (key,)
                )
                rows.extend(r for r in (_row(x) for x in txn.fetchall()) if r)
            rows.sort(key=lambda r: (r["created_at_ms"], r["id"]))
            return rows

        return await self.db.runInteraction("pangea_seat_invitation_keys", select)

    async def canvas_invited(self, identity: CanvasIdentity) -> List[Dict]:
        """``invited`` rows, in any course, imported with exactly this Canvas
        identity."""
        await self.ensure()
        issuer, context_id, user_id = identity

        def select(txn: Any) -> List[Dict]:
            txn.execute(
                _SELECT + "WHERE state = 'invited' AND lti_issuer = ?"
                " AND lti_context_id = ? AND lti_user_id = ?"
                " ORDER BY created_at_ms, id",
                (issuer, context_id, user_id),
            )
            return [r for r in (_row(x) for x in txn.fetchall()) if r is not None]

        return await self.db.runInteraction("pangea_seat_invitation_canvas", select)

    async def get_request(self, invitation_id: str, user_id: str) -> Optional[Dict]:
        await self.ensure()

        def select(txn: Any) -> Optional[Dict]:
            txn.execute(
                _REQUEST_SELECT + "WHERE invitation_id = ? AND user_id = ?",
                (invitation_id, user_id),
            )
            return _request(txn.fetchone())

        return await self.db.runInteraction("pangea_invitation_request_get", select)

    async def requests_in_room(self, room_id: str) -> List[Dict[str, Any]]:
        """Every request on an ``invited`` row of this course."""
        await self.ensure()

        def select(txn: Any) -> List[Dict]:
            txn.execute(
                "SELECT a.invitation_id, a.user_id, a.requested_at_ms, a.decision"
                " FROM pangea_invitation_ack a"
                " JOIN pangea_seat_invitation i ON i.id = a.invitation_id"
                " WHERE i.course_room_id = ? AND i.state = 'invited'"
                " ORDER BY a.requested_at_ms, a.user_id",
                (room_id,),
            )
            return [r for r in (_request(x) for x in txn.fetchall()) if r is not None]

        return await self.db.runInteraction("pangea_invitation_requests_room", select)

    async def events(
        self,
        room_id: str,
        *,
        from_ms: Optional[int],
        to_ms: Optional[int],
        action: Optional[str],
        before: Optional[Tuple[int, str]],
    ) -> Tuple[List[Dict[str, Any]], Optional[Tuple[int, str]]]:
        """One page of this course's events, newest first, and the position
        after its last row when more follow. ``from_ms`` is inclusive,
        ``to_ms`` exclusive; ``before`` is a position from an earlier page.
        Keyset paging on (time, id), so with a fixed ``to`` the pages never
        shift as new events arrive."""
        await self.ensure()
        before_ts, before_id = before if before is not None else (None, None)

        def select(txn: Any) -> List[Dict[str, Any]]:
            # One fixed statement: each filter is off when its value is NULL.
            txn.execute(
                "SELECT event_id, ts_ms, actor, action, invitation_id, count"
                " FROM pangea_seat_invitation_event"
                " WHERE room_id = ?"
                " AND (? IS NULL OR ts_ms >= ?)"
                " AND (? IS NULL OR ts_ms < ?)"
                " AND (? IS NULL OR action = ?)"
                " AND (? IS NULL OR ts_ms < ? OR (ts_ms = ? AND event_id < ?))"
                " ORDER BY ts_ms DESC, event_id DESC LIMIT ?",
                (
                    room_id,
                    from_ms,
                    from_ms,
                    to_ms,
                    to_ms,
                    action,
                    action,
                    before_ts,
                    before_ts,
                    before_ts,
                    before_id,
                    EVENTS_PAGE + 1,
                ),
            )
            return [dict(zip(EVENT_COLUMNS, raw)) for raw in txn.fetchall()]

        rows = await self.db.runInteraction("pangea_invitation_events", select)
        return _page(rows)

    async def managed_events(
        self,
        room_id: str,
        *,
        from_ms: Optional[int],
        to_ms: Optional[int],
        before: Optional[Tuple[int, str]],
    ) -> Tuple[List[Dict[str, Any]], Optional[Tuple[int, str]]]:
        """One page of this course's managed-account events, paged as
        ``events`` is."""
        await self.ensure()
        before_ts, before_id = before if before is not None else (None, None)

        def select(txn: Any) -> List[Dict[str, Any]]:
            txn.execute(
                "SELECT event_id, ts_ms, user_id, actor, action, via, detail"
                " FROM pangea_managed_account_event"
                " WHERE room_id = ?"
                " AND (? IS NULL OR ts_ms >= ?)"
                " AND (? IS NULL OR ts_ms < ?)"
                " AND (? IS NULL OR ts_ms < ? OR (ts_ms = ? AND event_id < ?))"
                " ORDER BY ts_ms DESC, event_id DESC LIMIT ?",
                (
                    room_id,
                    from_ms,
                    from_ms,
                    to_ms,
                    to_ms,
                    before_ts,
                    before_ts,
                    before_ts,
                    before_id,
                    EVENTS_PAGE + 1,
                ),
            )
            return [dict(zip(MANAGED_EVENT_COLUMNS, raw)) for raw in txn.fetchall()]

        rows = await self.db.runInteraction("pangea_managed_account_events", select)
        return _page(rows)

    async def left_since(
        self, room_id: str, since_ms: int
    ) -> Tuple[int, Optional[int]]:
        """How many students' newest row of this course after ``since_ms`` is
        ``left``, and the newest row's time after it (None when none): the
        dashboard's count of students who left since an admin last looked. A
        student who rejoined, graduated or was moved since does not count; a
        removal or ban is not a leave. "Newest" is the ledger's own order,
        (time, id), as ``managed_events`` pages it. One statement, read on the
        (room_id, ts_ms, event_id) index."""
        await self.ensure()

        def select(txn: Any) -> Tuple[int, Optional[int]]:
            txn.execute(
                "SELECT"
                " (SELECT COUNT(*) FROM pangea_managed_account_event e"
                "  WHERE e.room_id = ? AND e.ts_ms > ? AND e.action = ?"
                "  AND e.user_id IS NOT NULL"
                "  AND NOT EXISTS (SELECT 1 FROM pangea_managed_account_event n"
                "   WHERE n.room_id = e.room_id AND n.user_id = e.user_id"
                "   AND (n.ts_ms > e.ts_ms"
                "    OR (n.ts_ms = e.ts_ms AND n.event_id > e.event_id)))),"
                " (SELECT MAX(ts_ms) FROM pangea_managed_account_event"
                "  WHERE room_id = ? AND ts_ms > ?)",
                (room_id, since_ms, MANAGED_LEFT, room_id, since_ms),
            )
            count, newest = txn.fetchone()
            return int(count), None if newest is None else int(newest)

        return await self.db.runInteraction("pangea_managed_account_left", select)

    async def joined_claimants(self, room_id: str) -> Dict[str, str]:
        """claimant -> invitation id, for this course's joined rows."""
        await self.ensure()

        def select(txn: Any) -> Dict[str, str]:
            txn.execute(
                "SELECT claimant, id FROM pangea_seat_invitation"
                " WHERE course_room_id = ? AND state = 'joined'",
                (room_id,),
            )
            return {r[0]: r[1] for r in txn.fetchall()}

        return await self.db.runInteraction("pangea_invitation_claimants", select)

    async def managed_record(
        self, user_id: str, room_id: str
    ) -> Optional[Dict[str, Any]]:
        await self.ensure()

        def select(txn: Any) -> Optional[Dict]:
            return _record(txn, user_id, room_id)

        return await self.db.runInteraction("pangea_managed_account_get", select)

    async def managed_in_room(self, room_id: str) -> List[Dict[str, Any]]:
        """Every record of this course, managed, asked or declined, for the
        roster."""
        await self.ensure()

        def select(txn: Any) -> List[Dict]:
            txn.execute(
                _RECORD_SELECT + "WHERE course_room_id = ? ORDER BY user_id",
                (room_id,),
            )
            return [dict(zip(RECORD_COLUMNS, raw)) for raw in txn.fetchall()]

        return await self.db.runInteraction("pangea_managed_account_room", select)

    async def managing_courses(self, user_ids: Sequence[str]) -> Dict[str, List[str]]:
        """The courses managing each of ``user_ids``; users not managed are
        left out."""
        if not user_ids:
            return {}
        await self.ensure()

        def select(txn: Any) -> Dict[str, List[str]]:
            result: Dict[str, List[str]] = {}
            for user_id in user_ids:
                txn.execute(
                    "SELECT course_room_id FROM pangea_managed_account"
                    " WHERE user_id = ? AND status = 'managed'"
                    " ORDER BY course_room_id",
                    (user_id,),
                )
                rooms = [room_id for (room_id,) in txn.fetchall()]
                if rooms:
                    result[user_id] = rooms
            return result

        return await self.db.runInteraction("pangea_managed_account_of", select)

    # --- Protected courses (protected.py) ---

    async def start_managed(
        self,
        room_id: str,
        user_id: str,
        *,
        actor: str,
        via: Optional[str],
        joined_at_ms: Optional[int],
        now_ms: int,
    ) -> bool:
        """Manage this member: a new record, or an asked or declined one made
        managed (``via`` None keeps the one it has). Returns whether
        management started now."""
        await self.ensure()

        def write(txn: Any) -> bool:
            self._managed_changed(txn, [user_id])
            return _insert_managed(
                txn,
                user_id,
                room_id,
                now_ms,
                actor=actor,
                via=via,
                at=joined_at_ms,
                start=True,
            )

        return await self.db.runInteraction("pangea_managed_account_start", write)

    async def ask(
        self,
        room_id: str,
        members: Sequence[Tuple[str, str, Optional[int]]],
        actor: str,
        now_ms: int,
        since: Optional[int] = None,
    ) -> List[str]:
        """Record each (member, how joined, when) as ``asked``, with a
        ``management_asked`` row: one with no record yet, or managed by a
        claim made before the course became Protected at ``since`` (default
        ``now_ms``), which did not ask them. Repeatable: a record made or
        answered since is left as it is. Returns those asked."""
        await self.ensure()

        def write(txn: Any) -> List[str]:
            self._managed_changed(txn, [user_id for user_id, _, _ in members])
            return [
                user_id
                for user_id, via, joined_at_ms in members
                if _ask(
                    txn,
                    room_id,
                    user_id,
                    via,
                    joined_at_ms,
                    actor,
                    now_ms,
                    now_ms if since is None else since,
                )
            ]

        return await self.db.runInteraction("pangea_managed_account_ask", write)

    async def answer(
        self,
        room_id: str,
        user_id: str,
        *,
        accept: bool,
        actor: str,
        now_ms: int,
        from_statuses: Sequence[str] = (ASKED,),
    ) -> Optional[str]:
        """Accept or decline management for a record in ``from_statuses``.
        Returns the status stored, or None when there is no such record."""
        await self.ensure()

        def write(txn: Any) -> Optional[str]:
            self._managed_changed(txn, [user_id])
            record = _record(txn, user_id, room_id)
            if record is None or record["status"] not in from_statuses:
                return None
            status = MANAGED if accept else DECLINED
            if status != record["status"]:
                # Conditional on the status read, so the answer and its ledger
                # row never disagree with what is stored.
                txn.execute(
                    "UPDATE pangea_managed_account SET status = ?,"
                    " created_at_ms = ? WHERE user_id = ? AND course_room_id = ?"
                    " AND status = ?",
                    (status, now_ms, user_id, room_id, record["status"]),
                )
                if txn.rowcount != 1:
                    stored = _record(txn, user_id, room_id)
                    return stored["status"] if stored is not None else None
                record_managed_event(
                    txn,
                    room_id=room_id,
                    user_id=user_id,
                    actor=actor,
                    action=MANAGEMENT_STARTED if accept else MANAGEMENT_DECLINED,
                    via=record["joined_via"] or VIA_UNKNOWN,
                    now_ms=now_ms,
                )
            return status

        return await self.db.runInteraction("pangea_managed_account_answer", write)

    async def record_removal(self, room_id: str, user_id: str, now_ms: int) -> bool:
        """The ``removed`` row for a member taken out of the course after
        declining, once they are out: only while the record is declined, and
        once per decline, so a retried decline never writes it twice.
        Returns whether it was written."""
        await self.ensure()

        def write(txn: Any) -> bool:
            record = _record(txn, user_id, room_id)
            if record is None or record["status"] != DECLINED:
                return False
            txn.execute(
                "SELECT 1 FROM pangea_managed_account_event e"
                " WHERE e.room_id = ? AND e.user_id = ? AND e.action = ?"
                " AND e.ts_ms >= (SELECT MAX(d.ts_ms)"
                " FROM pangea_managed_account_event d"
                " WHERE d.room_id = ? AND d.user_id = ? AND d.action = ?)",
                (room_id, user_id, REMOVED, room_id, user_id, MANAGEMENT_DECLINED),
            )
            if txn.fetchone() is not None:
                return False
            record_managed_event(
                txn,
                room_id=room_id,
                user_id=user_id,
                actor=SYSTEM,
                action=REMOVED,
                via=record["joined_via"] or VIA_UNKNOWN,
                now_ms=now_ms,
            )
            return True

        return await self.db.runInteraction("pangea_managed_account_removal", write)

    async def record_managed(
        self,
        room_id: str,
        action: str,
        actor: str,
        now_ms: int,
        *,
        user_id: str,
    ) -> int:
        """A ledger row for ``user_id`` while this course manages them.
        Returns the rows written; none for a student not managed here."""
        await self.ensure()

        def write(txn: Any) -> int:
            txn.execute(
                "SELECT joined_via FROM pangea_managed_account"
                " WHERE course_room_id = ? AND user_id = ? AND status = 'managed'",
                (room_id, user_id),
            )
            row = txn.fetchone()
            if row is None:
                return 0
            record_managed_event(
                txn,
                room_id=room_id,
                user_id=user_id,
                actor=actor,
                action=action,
                via=row[0] or VIA_UNKNOWN,
                now_ms=now_ms,
            )
            return 1

        return await self.db.runInteraction("pangea_managed_account_record", write)

    async def record_control_change(
        self, room_id: str, actor: str, now_ms: int, details: Sequence[str]
    ) -> None:
        """One course-level ledger row (no student) per control changed, e.g.
        ``outside.dms=on``, whether or not anyone is managed yet."""
        await self.ensure()

        def write(txn: Any) -> None:
            for detail in details:
                record_managed_event(
                    txn,
                    room_id=room_id,
                    user_id=None,
                    actor=actor,
                    action=CONTROL_CHANGED,
                    via=None,
                    now_ms=now_ms,
                    detail=detail,
                )

        await self.db.runInteraction("pangea_managed_account_control", write)

    # --- graduation and support moves ---

    async def graduate(
        self,
        room_id: str,
        user_ids: Optional[Sequence[str]],
        actor: str,
        now_ms: int,
    ) -> List[str]:
        """End this course's management of ``user_ids`` (every managed student
        when None), each with a ``graduated`` row. Returns those graduated."""
        await self.ensure()

        def write(txn: Any) -> List[str]:
            txn.execute(
                "SELECT user_id, joined_via FROM pangea_managed_account"
                " WHERE course_room_id = ? AND status = 'managed' ORDER BY user_id",
                (room_id,),
            )
            rows = [r for r in txn.fetchall() if user_ids is None or r[0] in user_ids]
            self._managed_changed(txn, [user_id for user_id, _ in rows])
            graduated: List[str] = []
            for user_id, via in rows:
                # Still managed: a concurrent graduation or move since the
                # read keeps its own record and row.
                txn.execute(
                    "UPDATE pangea_managed_account SET status = 'graduated',"
                    " graduated_by = ?, graduated_at_ms = ?, graduation_seen_ms = NULL"
                    " WHERE user_id = ? AND course_room_id = ? AND status = 'managed'",
                    (actor, now_ms, user_id, room_id),
                )
                if txn.rowcount != 1:
                    continue
                graduated.append(user_id)
                record_managed_event(
                    txn,
                    room_id=room_id,
                    user_id=user_id,
                    actor=actor,
                    action=GRADUATION,
                    via=via or VIA_UNKNOWN,
                    now_ms=now_ms,
                )
            return graduated

        return await self.db.runInteraction("pangea_managed_account_graduate", write)

    async def graduates(
        self, room_id: str, user_ids: Optional[Sequence[str]]
    ) -> Dict[str, int]:
        """Of ``user_ids`` (every student when None), those graduated from
        this course, each with when."""
        await self.ensure()

        def select(txn: Any) -> Dict[str, int]:
            txn.execute(
                "SELECT user_id, graduated_at_ms FROM pangea_managed_account"
                " WHERE course_room_id = ? AND status = 'graduated'",
                (room_id,),
            )
            return {
                user_id: at
                for user_id, at in txn.fetchall()
                if user_ids is None or user_id in user_ids
            }

        return await self.db.runInteraction("pangea_managed_account_graduates", select)

    async def asked_courses(self, user_id: str) -> List[str]:
        """The courses whose question the student has not answered yet."""
        await self.ensure()

        def select(txn: Any) -> List[str]:
            txn.execute(
                "SELECT course_room_id FROM pangea_managed_account"
                " WHERE user_id = ? AND status = 'asked' ORDER BY course_room_id",
                (user_id,),
            )
            return [room_id for (room_id,) in txn.fetchall()]

        return await self.db.runInteraction("pangea_managed_account_asked", select)

    async def withdraw_asks(self, room_id: str) -> None:
        """Take back the questions of a deleted course: it can manage nobody,
        and no answer means anything any more."""
        await self.ensure()

        def write(txn: Any) -> None:
            txn.execute(
                "DELETE FROM pangea_managed_account"
                " WHERE course_room_id = ? AND status = 'asked'",
                (room_id,),
            )

        await self.db.runInteraction("pangea_managed_account_withdraw", write)

    async def unseen_graduations(self, user_id: str) -> List[Dict[str, Any]]:
        await self.ensure()

        def select(txn: Any) -> List[Dict[str, Any]]:
            txn.execute(
                "SELECT course_room_id, graduated_by, graduated_at_ms"
                " FROM pangea_managed_account WHERE user_id = ?"
                " AND status = 'graduated' AND graduation_seen_ms IS NULL"
                " ORDER BY graduated_at_ms",
                (user_id,),
            )
            keys = ("room_id", "graduated_by", "graduated_at_ms")
            return [dict(zip(keys, raw)) for raw in txn.fetchall()]

        return await self.db.runInteraction("pangea_managed_account_unseen", select)

    async def see_graduation(self, user_id: str, room_id: str, now_ms: int) -> bool:
        """Mark the student's graduation from this course seen; False when
        there is none."""
        await self.ensure()

        def write(txn: Any) -> bool:
            txn.execute(
                "UPDATE pangea_managed_account"
                " SET graduation_seen_ms = COALESCE(graduation_seen_ms, ?)"
                " WHERE user_id = ? AND course_room_id = ? AND status = 'graduated'",
                (now_ms, user_id, room_id),
            )
            return bool(txn.rowcount == 1)

        return await self.db.runInteraction("pangea_managed_account_seen", write)

    async def move_managed(
        self, user_id: str, from_room: str, to_room: str, actor: str, now_ms: int
    ) -> bool:
        """The team moves a managed student's management to another course,
        with a ``moved`` row in each. False when ``from_room`` does not manage
        them."""
        await self.ensure()

        def write(txn: Any) -> bool:
            self._managed_changed(txn, [user_id])
            txn.execute(
                "UPDATE pangea_managed_account SET status = 'moved'"
                " WHERE user_id = ? AND course_room_id = ? AND status = 'managed'",
                (user_id, from_room),
            )
            if txn.rowcount != 1:
                return False
            source = _record(txn, user_id, from_room) or {}
            via, joined_at = source.get("joined_via"), source.get("joined_at_ms")
            txn.execute(
                "INSERT INTO pangea_managed_account (user_id, course_room_id,"
                " created_at_ms, status, joined_via, joined_at_ms)"
                " VALUES (?, ?, ?, 'managed', ?, ?)"
                " ON CONFLICT (user_id, course_room_id) DO UPDATE"
                " SET status = 'managed', created_at_ms = ?, joined_via = ?,"
                " joined_at_ms = ?",
                (user_id, to_room, now_ms, via, joined_at, now_ms, via, joined_at),
            )
            for room_id, detail in ((from_room, "to"), (to_room, "from")):
                other = to_room if room_id == from_room else from_room
                record_managed_event(
                    txn,
                    room_id=room_id,
                    user_id=user_id,
                    actor=actor,
                    action=MOVED,
                    via=via or VIA_UNKNOWN,
                    now_ms=now_ms,
                    detail=f"{detail} {other}",
                )
            return True

        return await self.db.runInteraction("pangea_managed_account_move", write)

    # --- suspension (suspension.py) ---

    async def suspension(self, user_id: str) -> Optional[Dict[str, Any]]:
        """The course suspension of ``user_id``: the course, who and when."""
        await self.ensure()

        def select(txn: Any) -> Optional[Dict[str, Any]]:
            return _suspension(txn, user_id)

        return await self.db.runInteraction("pangea_managed_suspension_get", select)

    async def set_suspended(
        self,
        room_id: str,
        user_id: str,
        suspended: bool,
        actor: str,
        now_ms: int,
        flag: "SuspensionFlag",
        *,
        detail: Optional[str] = None,
        managing: bool = True,
        unprotected: Optional[Collection[str]] = None,
    ) -> str:
        """Suspend or reinstate ``user_id`` for this course in one transaction:
        Synapse's own flag (``flag``), the course's row and the history row,
        so no two concurrent changes, on any process, leave them apart.

        Returns ``SUSPENDED_NOW`` or ``REINSTATED_NOW`` when it changed,
        ``UNCHANGED`` when it already was so, ``NOT_MANAGED`` (this course
        does not manage the student now, read in the transaction; graduation
        ending a suspension passes ``managing=False`` and ``unprotected``, the
        courses whose records it read as not Protected: any other course
        managing the student by now also answers ``NOT_MANAGED``) or
        ``BY_PANGEA`` (the flag is
        set with no course's row: the team's, not a course's to change)."""
        await self.ensure()

        def write(txn: Any) -> str:
            row = _suspension(txn, user_id)
            flagged = flag.read_txn(txn, user_id)
            if row is None and flagged:
                return BY_PANGEA
            record = _record(txn, user_id, room_id)
            if managing and (record is None or record["status"] != MANAGED):
                return NOT_MANAGED
            if unprotected is not None:
                txn.execute(
                    "SELECT course_room_id FROM pangea_managed_account"
                    " WHERE user_id = ? AND status = 'managed'",
                    (user_id,),
                )
                if any(room not in unprotected for (room,) in txn.fetchall()):
                    return NOT_MANAGED
            if (row is not None) == suspended and flagged == suspended:
                return UNCHANGED
            flag.set_txn(txn, user_id, suspended)
            if suspended:
                txn.execute(
                    "INSERT INTO pangea_managed_suspension"
                    " (user_id, course_room_id, actor, suspended_at_ms)"
                    " VALUES (?, ?, ?, ?) ON CONFLICT (user_id) DO NOTHING",
                    (user_id, room_id, actor, now_ms),
                )
            else:
                txn.execute(
                    "DELETE FROM pangea_managed_suspension WHERE user_id = ?",
                    (user_id,),
                )
            if (row is not None) == suspended:
                # Only the flag was out of step with the row: repaired, and
                # nothing happened to record.
                return UNCHANGED
            record_managed_event(
                txn,
                room_id=room_id,
                user_id=user_id,
                actor=actor,
                action=SUSPENDED if suspended else REINSTATED,
                via=(record or {}).get("joined_via") or VIA_UNKNOWN,
                now_ms=now_ms,
                detail=detail,
            )
            return SUSPENDED_NOW if suspended else REINSTATED_NOW

        return await self.db.runInteraction("pangea_managed_set_suspended", write)

    # --- writes ---

    async def add(
        self,
        room_id: str,
        entries: Sequence[Tuple[Optional[str], str]],
        source: str,
        invited_by: str,
        now_ms: int,
        new_id: Any,
        member_user_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Add (email as entered or None, email key) pairs to a course.
        ``member_user_id`` is the course member an "Invite to a seat" row is
        made for (``source=member``); None for every other source.

        Per (course, key): a live row is returned unchanged; a ``revoked`` or
        ``left`` row is reset to a fresh ``invited`` row from this inviter,
        source and address (claimant and Canvas identity cleared, its
        requests and decisions deleted, send count kept); otherwise a row is
        created. One ``students_added`` event counts the rows created or
        reset (none when nothing changed); ``invited_by`` is its actor.
        Returns one row per entry, in entry order.
        """
        await self.ensure()

        def write(txn: Any) -> List[Dict]:
            by_key: Dict[str, Dict] = {}
            changed: List[str] = []
            for email, key in entries:
                if key in by_key:
                    continue
                txn.execute(
                    "INSERT INTO pangea_seat_invitation"
                    " (id, course_room_id, email_key, email, state, source,"
                    "  invited_by, send_count, created_at_ms, member_user_id)"
                    " VALUES (?, ?, ?, ?, 'invited', ?, ?, 0, ?, ?)"
                    " ON CONFLICT (course_room_id, email_key) DO NOTHING",
                    (
                        new_id(),
                        room_id,
                        key,
                        email,
                        source,
                        invited_by,
                        now_ms,
                        member_user_id,
                    ),
                )
                inserted = txn.rowcount == 1
                row = _select_one(
                    txn,
                    "WHERE course_room_id = ? AND email_key = ?",
                    (room_id, key),
                )
                if row is None:
                    raise RuntimeError("invitation row missing after insert")
                if inserted:
                    changed.append(row["id"])
                if row["state"] in (STATE_REVOKED, STATE_LEFT):
                    changed.append(row["id"])
                    # A fresh invitation from this inviter, source and
                    # address; only the send count carries over. A Canvas
                    # identity is cleared: this path is never a Canvas import.
                    txn.execute(
                        "UPDATE pangea_seat_invitation SET state = 'invited',"
                        " claimant = NULL, joined_at_ms = NULL, joined_via = NULL,"
                        " email = ?,"
                        " source = ?, invited_by = ?, created_at_ms = ?,"
                        " lti_issuer = NULL, lti_context_id = NULL,"
                        " lti_user_id = NULL, member_user_id = ?,"
                        " send_at_ms = NULL WHERE id = ?",
                        (email, source, invited_by, now_ms, member_user_id, row["id"]),
                    )
                    txn.execute(
                        "DELETE FROM pangea_invitation_ack WHERE invitation_id = ?",
                        (row["id"],),
                    )
                    row = _select_one(txn, "WHERE id = ?", (row["id"],))
                    if row is None:
                        raise RuntimeError("invitation row missing after reset")
                by_key[key] = row
            if changed:
                record_event(
                    txn,
                    room_id=room_id,
                    actor=invited_by,
                    action=STUDENTS_ADDED,
                    now_ms=now_ms,
                    invitation_id=changed[0] if len(changed) == 1 else None,
                    count=len(changed),
                )
            return [by_key[key] for _, key in entries]

        return await self.db.runInteraction("pangea_seat_invitation_add", write)

    async def import_canvas(
        self,
        room_id: str,
        issuer: str,
        context_id: str,
        learners: Sequence[Tuple[str, str, str]],
        invited_by: str,
        now_ms: int,
        new_id: Any,
    ) -> Dict[str, Any]:
        """Upsert a Canvas roster (T11): (Canvas user id, email as Canvas
        sent it, canonical key) per learner with a valid email. In one
        transaction, per learner:

        1. a row of this course already bound to (issuer, user id): unchanged,
           its email never rewritten;
        2. else a row with the same canonical email: no Canvas identity ->
           the identity is attached and its state kept (``attached``); bound
           to another Canvas user -> unchanged, reported in ``conflicts``;
        3. else a new ``invited`` row, ``source=canvas`` (``imported``).

        Concurrent imports converge through the unique indexes: an insert or
        attach that a concurrent import beat fails on the index (Postgres
        reports a plain unique violation, which Synapse does not retry), and
        the whole transaction is run again on the new state, where step 1 or
        2 now finds that row.
        """
        await self.ensure()

        def write(txn: Any) -> Dict[str, Any]:
            counts = {"imported": 0, "attached": 0, "unchanged": 0}
            conflicts: List[str] = []
            for user_id, email, key in learners:
                bound = _select_one(
                    txn,
                    "WHERE course_room_id = ? AND lti_issuer = ? AND lti_user_id = ?",
                    (room_id, issuer, user_id),
                )
                if bound is not None:
                    counts["unchanged"] += 1
                    continue
                same_email = _select_one(
                    txn,
                    "WHERE course_room_id = ? AND email_key = ?",
                    (room_id, key),
                )
                if same_email is not None:
                    if same_email["lti_user_id"] is not None:
                        counts["unchanged"] += 1
                        if same_email["id"] not in conflicts:
                            conflicts.append(same_email["id"])
                        continue
                    txn.execute(
                        "UPDATE pangea_seat_invitation SET lti_issuer = ?,"
                        " lti_context_id = ?, lti_user_id = ?"
                        " WHERE id = ? AND lti_user_id IS NULL",
                        (issuer, context_id, user_id, same_email["id"]),
                    )
                    if txn.rowcount != 1:
                        raise RuntimeError("invitation identity changed under lock")
                    counts["attached"] += 1
                    continue
                txn.execute(
                    "INSERT INTO pangea_seat_invitation"
                    " (id, course_room_id, email_key, email, state, source,"
                    "  invited_by, send_count, created_at_ms,"
                    "  lti_issuer, lti_context_id, lti_user_id)"
                    " VALUES (?, ?, ?, ?, 'invited', ?, ?, 0, ?, ?, ?, ?)",
                    (
                        new_id(),
                        room_id,
                        key,
                        email,
                        SOURCE_CANVAS,
                        invited_by,
                        now_ms,
                        issuer,
                        context_id,
                        user_id,
                    ),
                )
                counts["imported"] += 1
            record_event(
                txn,
                room_id=room_id,
                actor=invited_by,
                action=CANVAS_ROSTER_IMPORTED,
                now_ms=now_ms,
                count=counts["imported"],
            )
            return {**counts, "conflicts": conflicts}

        for attempt in range(IMPORT_ATTEMPTS):
            try:
                return await self.db.runInteraction(
                    "pangea_seat_invitation_import_canvas", write
                )
            except Exception as error:
                if not is_integrity_error(error) or attempt + 1 == IMPORT_ATTEMPTS:
                    raise
        raise RuntimeError("unreachable")

    async def reserve_send(
        self,
        room_id: str,
        invitation_id: str,
        expected: int,
        now_ms: int,
        early: bool = False,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Compare-and-set the send count before a send. The send's event is
        written by ``record_sent`` once the email is accepted.

        Returns ("reserved", row before), ("not_invited", None), ("stale", None)
        or ("scheduled", None) for a row waiting for its ``send_at_ms``, which
        only an ``early`` send may email. The reservation clears that time in
        the same write, so the loop's claim of the row finds it gone."""
        await self.ensure()

        def write(txn: Any) -> Tuple[str, Optional[Dict]]:
            row = _select_one(
                txn,
                "WHERE id = ? AND course_room_id = ?",
                (invitation_id, room_id),
            )
            if row is None or row["state"] != STATE_INVITED:
                return "not_invited", None
            if row["send_at_ms"] is not None and not early:
                return "scheduled", None
            txn.execute(
                "UPDATE pangea_seat_invitation SET send_count = send_count + 1,"
                " last_sent_at_ms = ?, send_at_ms = NULL"
                " WHERE id = ? AND state = 'invited' AND send_count = ?",
                (now_ms, invitation_id, expected),
            )
            if txn.rowcount != 1:
                return "stale", None
            return "reserved", row

        return await self.db.runInteraction("pangea_seat_invitation_send", write)

    async def schedule_send(
        self,
        room_id: str,
        invitation_id: str,
        expected: int,
        send_at_ms: int,
        actor: str,
        now_ms: int,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Set when this row's email goes out, compare-and-set on the send
        count as a send is. A call with the time already set changes nothing,
        so a retried call records one event.

        Returns ("scheduled", row), ("not_invited", None) or ("stale", None)."""
        await self.ensure()

        def write(txn: Any) -> Tuple[str, Optional[Dict]]:
            row = _select_one(
                txn,
                "WHERE id = ? AND course_room_id = ?",
                (invitation_id, room_id),
            )
            if row is None or row["state"] != STATE_INVITED:
                return "not_invited", None
            if row["send_count"] != expected:
                return "stale", None
            if row["send_at_ms"] == send_at_ms:
                return "scheduled", row
            txn.execute(
                "UPDATE pangea_seat_invitation SET send_at_ms = ?,"
                " first_due_ms = NULL"
                " WHERE id = ? AND state = 'invited' AND send_count = ?",
                (send_at_ms, invitation_id, expected),
            )
            if txn.rowcount != 1:
                return "stale", None
            record_event(
                txn,
                room_id=room_id,
                actor=actor,
                action=INVITE_SCHEDULED,
                now_ms=now_ms,
                invitation_id=invitation_id,
            )
            return "scheduled", _select_one(txn, "WHERE id = ?", (invitation_id,))

        return await self.db.runInteraction("pangea_seat_invitation_schedule", write)

    async def next_due(self, now_ms: int) -> Optional[Dict[str, Any]]:
        """The oldest due row, or None."""
        await self.ensure()

        def select(txn: Any) -> Optional[Dict]:
            return _select_one(
                txn,
                "WHERE state = 'invited' AND send_at_ms IS NOT NULL"
                " AND send_at_ms <= ? ORDER BY send_at_ms, id LIMIT 1",
                (now_ms,),
            )

        return await self.db.runInteraction("pangea_seat_invitation_due", select)

    async def claim_due(self, row: Dict[str, Any], now_ms: int) -> bool:
        """Claim a row read from ``next_due``, unless it changed since: revoked,
        claimed, sent or rescheduled. The claim takes the row out of the due
        set and counts the send before any email, in one compare-and-set, so no
        second claim, restart or send call can email it again."""

        def write(txn: Any) -> bool:
            txn.execute(
                "UPDATE pangea_seat_invitation SET send_count = send_count + 1,"
                " last_sent_at_ms = ?, send_at_ms = NULL"
                " WHERE id = ? AND state = 'invited' AND send_count = ?"
                " AND send_at_ms = ?",
                (now_ms, row["id"], row["send_count"], row["send_at_ms"]),
            )
            return bool(txn.rowcount == 1)

        return await self.db.runInteraction("pangea_seat_invitation_claim_due", write)

    async def unschedule_course(self, room_id: str) -> int:
        """Stop waiting to send this course's invitations; how many were
        waiting. They stay on the roster for the teacher to send."""
        await self.ensure()

        def write(txn: Any) -> int:
            txn.execute(
                "UPDATE pangea_seat_invitation SET send_at_ms = NULL"
                " WHERE course_room_id = ? AND state = 'invited'"
                " AND send_at_ms IS NOT NULL",
                (room_id,),
            )
            return int(txn.rowcount)

        return await self.db.runInteraction("pangea_seat_invitation_unschedule", write)

    async def release_send(
        self,
        before: Dict[str, Any],
        keep_schedule: bool = False,
        retry_at: Optional[int] = None,
    ) -> None:
        """Undo a reservation whose email was not sent, unless the row moved
        on. A failed send wrote no event, so the ledger is untouched.
        ``keep_schedule`` puts a claimed row back in the due set; ``retry_at``
        puts it back at that time instead, and ``first_due_ms`` keeps the time
        it was first due, which the retry window is measured from. A time set
        since the claim stands either way."""

        def write(txn: Any) -> None:
            txn.execute(
                "UPDATE pangea_seat_invitation"
                " SET send_count = ?, last_sent_at_ms = ?,"
                " first_due_ms = CASE WHEN send_at_ms IS NULL"
                " THEN COALESCE(first_due_ms, ?) ELSE first_due_ms END,"
                " send_at_ms = COALESCE(send_at_ms, ?)"
                " WHERE id = ? AND send_count = ?",
                (
                    before["send_count"],
                    before["last_sent_at_ms"],
                    before["send_at_ms"] if retry_at is not None else None,
                    (
                        retry_at
                        if retry_at is not None
                        else (before["send_at_ms"] if keep_schedule else None)
                    ),
                    before["id"],
                    before["send_count"] + 1,
                ),
            )

        await self.db.runInteraction("pangea_seat_invitation_unsend", write)

    async def record_sent(
        self, before: Dict[str, Any], actor: str, now_ms: int
    ) -> None:
        """The email of a reserved send was accepted: append its
        ``invite_sent`` (first send) or ``invite_resent`` event. This is the
        step that completes the send, so a failed send writes no event."""
        await self.ensure()

        def write(txn: Any) -> None:
            record_event(
                txn,
                room_id=before["course_room_id"],
                actor=actor,
                action=INVITE_SENT if before["send_count"] == 0 else INVITE_RESENT,
                now_ms=now_ms,
                invitation_id=before["id"],
            )

        await self.db.runInteraction("pangea_seat_invitation_sent", write)

    async def revoke(
        self, room_id: str, invitation_id: str, actor: str, now_ms: int
    ) -> Optional[Dict]:
        """Revoke. A claimant's managed record stays (#799). None if no such
        invitation in this course."""
        await self.ensure()

        def write(txn: Any) -> Optional[Dict]:
            _lock(txn, invitation_id)
            row = _select_one(
                txn,
                "WHERE id = ? AND course_room_id = ?",
                (invitation_id, room_id),
            )
            if row is None:
                return None
            if row["state"] == STATE_REVOKED:
                return row
            txn.execute(
                "UPDATE pangea_seat_invitation SET state = 'revoked' WHERE id = ?",
                (invitation_id,),
            )
            record_event(
                txn,
                room_id=room_id,
                actor=actor,
                action=INVITATION_WITHDRAWN,
                now_ms=now_ms,
                invitation_id=invitation_id,
            )
            return _select_one(txn, "WHERE id = ?", (invitation_id,))

        return await self.db.runInteraction("pangea_seat_invitation_revoke", write)

    async def release_on_leave(
        self, room_id: str, user_id: str, now_ms: int
    ) -> Optional[str]:
        """The claimant left, or was removed from, the course: set its joined
        invitation ``left``. The managed record stays (#799). Returns the
        invitation id released, if any."""
        await self.ensure()

        def write(txn: Any) -> Optional[str]:
            row = _joined_in_course(txn, room_id, user_id)
            if row is None:
                return None
            _lock(txn, row["id"])
            txn.execute(
                "UPDATE pangea_seat_invitation SET state = 'left'"
                " WHERE id = ? AND state = 'joined' AND claimant = ?",
                (row["id"], user_id),
            )
            if txn.rowcount != 1:
                return None
            record_event(
                txn,
                room_id=room_id,
                actor=SYSTEM,
                action=STUDENT_LEFT,
                now_ms=now_ms,
                invitation_id=row["id"],
            )
            return row["id"]

        return await self.db.runInteraction("pangea_seat_invitation_left", write)

    async def set_managed(self, invitation_id: str, user_id: str, now_ms: int) -> str:
        """Insert the managed record for one joined invitation, if missing.
        Idempotent; never deletes (#799). Returns "inserted", "unchanged" or
        "not_joined"."""
        await self.ensure()

        def write(txn: Any) -> str:
            _lock(txn, invitation_id)
            row = _select_one(txn, "WHERE id = ?", (invitation_id,))
            if row is None or row["state"] != STATE_JOINED:
                return "not_joined"
            if row["claimant"] != user_id:
                return "not_joined"
            self._managed_changed(txn, [user_id])
            # A claimant who was an admin at the claim: management starts
            # now, recorded with how they joined (unknown for a claim made
            # before that was kept).
            inserted = _insert_managed(
                txn,
                user_id,
                row["course_room_id"],
                now_ms,
                actor=SYSTEM,
                via=row["joined_via"] or VIA_UNKNOWN,
            )
            return "inserted" if inserted else "unchanged"

        return await self.db.runInteraction("pangea_managed_account_set", write)

    async def record_request(
        self, invitation_id: str, user_id: str, now_ms: int, consent: bool = False
    ) -> Tuple[str, Optional[Dict]]:
        """Record this account's request on an ``invited`` row (the caller
        has checked that the account does not have the invited address
        verified). Idempotent: an existing request and its decision stay.
        ``consent`` records that the account accepted management (#799).
        Returns ("ok", request), ("not_live", None), or
        ("already_in_course", None) when the account holds a joined
        invitation in this course: then nothing is written (owner rule
        2026-10-11), checked here, in the write's own transaction."""
        await self.ensure()

        def write(txn: Any) -> Tuple[str, Optional[Dict]]:
            _lock(txn, invitation_id)
            row = _select_one(txn, "WHERE id = ?", (invitation_id,))
            if row is None or row["state"] != STATE_INVITED:
                return "not_live", None
            if _joined_in_course(txn, row["course_room_id"], user_id) is not None:
                return "already_in_course", None
            consented = now_ms if consent else None
            txn.execute(
                "INSERT INTO pangea_invitation_ack"
                " (invitation_id, user_id, requested_at_ms, decision, consented_ms)"
                " VALUES (?, ?, ?, NULL, ?)"
                " ON CONFLICT (invitation_id, user_id) DO NOTHING",
                (invitation_id, user_id, now_ms, consented),
            )
            if txn.rowcount != 1 and consent:
                # Consent given on opening again is kept with the request.
                txn.execute(
                    "UPDATE pangea_invitation_ack SET consented_ms = ?"
                    " WHERE invitation_id = ? AND user_id = ? AND consented_ms IS NULL",
                    (now_ms, invitation_id, user_id),
                )
            elif txn.rowcount == 1:
                record_event(
                    txn,
                    room_id=row["course_room_id"],
                    actor=SYSTEM,
                    action=REQUEST_MADE,
                    now_ms=now_ms,
                    invitation_id=invitation_id,
                )
            txn.execute(
                _REQUEST_SELECT + "WHERE invitation_id = ? AND user_id = ?",
                (invitation_id, user_id),
            )
            return "ok", _request(txn.fetchone())

        return await self.db.runInteraction("pangea_invitation_request", write)

    async def deny(
        self, invitation_id: str, user_id: str, actor: str, now_ms: int
    ) -> Tuple[str, Optional[Dict]]:
        """Deny this account's request on an ``invited`` row. Returns
        ("ok", row), ("no_request", None) or ("not_live", row)."""
        await self.ensure()

        def write(txn: Any) -> Tuple[str, Optional[Dict]]:
            _lock(txn, invitation_id)
            row = _select_one(txn, "WHERE id = ?", (invitation_id,))
            if row is None:
                return "no_request", None
            txn.execute(
                "SELECT decision FROM pangea_invitation_ack"
                " WHERE invitation_id = ? AND user_id = ?",
                (invitation_id, user_id),
            )
            request = txn.fetchone()
            if request is None:
                return "no_request", None
            if row["state"] != STATE_INVITED:
                return "not_live", row
            if request[0] != DECISION_DENIED:
                txn.execute(
                    "UPDATE pangea_invitation_ack SET decision = 'denied'"
                    " WHERE invitation_id = ? AND user_id = ?",
                    (invitation_id, user_id),
                )
                record_event(
                    txn,
                    room_id=row["course_room_id"],
                    actor=actor,
                    action=REQUEST_DENIED,
                    now_ms=now_ms,
                    invitation_id=invitation_id,
                )
            return "ok", row

        return await self.db.runInteraction("pangea_invitation_deny", write)

    async def claim_txn(
        self,
        invitation_id: str,
        user_id: str,
        *,
        email_match: bool,
        grant: bool,
        now_ms: int,
        managed: bool = True,
        canvas_identity: Optional[CanvasIdentity] = None,
        actor: str = SYSTEM,
        ask: bool = False,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """The claim's database step (C2.4 step 2), all or nothing.

        Claims only an ``invited`` row, and only on one of (seats amendment
        2026-10-10): the account's verified email matches (``email_match``);
        its request on the row is granted, now (``grant``, the teacher
        ``actor``'s Grant) or before; or ``canvas_identity`` (issuer, Canvas
        course, Canvas user id of the account's own Canvas link) equals the
        identity the row was imported with. And only when the account holds
        no other joined invitation in the course. A grant is recorded only
        together with the claim it allows. ``managed`` is False when the
        claimant administers the course (owner amendment 2026-10-09): no
        managed record is written. With ``ask`` the claimant is asked
        instead, as ``ask`` asks a member.
        The claim and a grant are recorded as events in the same transaction.
        """
        await self.ensure()

        def write(txn: Any) -> Tuple[str, Optional[Dict]]:
            _lock(txn, invitation_id)
            row = _select_one(txn, "WHERE id = ?", (invitation_id,))
            if row is None:
                return NOT_LIVE, None
            if row["state"] == STATE_JOINED and row["claimant"] == user_id:
                return CLAIMED, row
            if row["state"] != STATE_INVITED:
                return NOT_LIVE, row
            txn.execute(
                "SELECT decision FROM pangea_invitation_ack"
                " WHERE invitation_id = ? AND user_id = ?",
                (invitation_id, user_id),
            )
            request = txn.fetchone()
            granted = request is not None and (grant or request[0] == DECISION_GRANTED)
            if not (email_match or granted or canvas_match(row, canvas_identity)):
                return NOT_ELIGIBLE, row
            room_id = row["course_room_id"]
            # One claimed invitation per (course, account). The joined-per-
            # course index backs this for concurrent claims.
            if _joined_in_course(txn, room_id, user_id) is not None:
                return ALREADY_CLAIMED_IN_COURSE, row
            # How the claim was admitted, from what this transaction read, not
            # the caller's flag: a request granted here or before, else the
            # Canvas identity, else the verified address.
            if granted:
                joined_via = VIA_GRANT
            elif canvas_match(row, canvas_identity):
                joined_via = VIA_CANVAS
            else:
                joined_via = VIA_EMAIL
            grant_now = grant and request is not None and request[0] != DECISION_GRANTED
            if grant_now:
                txn.execute(
                    "UPDATE pangea_invitation_ack SET decision = 'granted'"
                    " WHERE invitation_id = ? AND user_id = ?",
                    (invitation_id, user_id),
                )
                record_event(
                    txn,
                    room_id=room_id,
                    actor=actor,
                    action=REQUEST_GRANTED,
                    now_ms=now_ms,
                    invitation_id=invitation_id,
                )
            txn.execute(
                "UPDATE pangea_seat_invitation"
                " SET state = 'joined', claimant = ?, joined_at_ms = ?,"
                " joined_via = ? WHERE id = ? AND state = 'invited'",
                (user_id, now_ms, joined_via, invitation_id),
            )
            record_event(
                txn,
                room_id=room_id,
                actor=SYSTEM,
                action=INVITATION_CLAIMED,
                now_ms=now_ms,
                invitation_id=invitation_id,
            )
            if managed:
                self._managed_changed(txn, [user_id])
            if managed and ask:
                _ask(
                    txn,
                    room_id,
                    user_id,
                    joined_via,
                    now_ms,
                    actor if grant_now else SYSTEM,
                    now_ms,
                    None,
                )
            elif managed:
                # After the claim, so its event follows the claim's. A record
                # kept from an earlier claim in this course (the student left
                # and was invited again) stays as it is, with no new event; an
                # asked or declined one is managed by this new claim.
                _insert_managed(
                    txn,
                    user_id,
                    room_id,
                    now_ms,
                    actor=actor if grant_now else SYSTEM,
                    via=joined_via,
                    start=True,
                )
            return CLAIMED, _select_one(txn, "WHERE id = ?", (invitation_id,))

        try:
            return await self.db.runInteraction("pangea_seat_invitation_claim", write)
        except Exception as error:
            if is_integrity_error(error):
                # The joined-per-course index caught a concurrent claim of
                # another invitation in this course by the same account.
                return ALREADY_CLAIMED_IN_COURSE, None
            raise


def _columns(txn: Any, table: str) -> List[str]:
    if isinstance(getattr(txn, "database_engine", None), PostgresEngine):
        txn.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = current_schema() AND table_name = ?",
            (table,),
        )
        return [r[0] for r in txn.fetchall()]
    txn.execute("SELECT name FROM pragma_table_info(?)", (table,))
    return [r[0] for r in txn.fetchall()]


def migrate(txn: Any) -> None:
    """Bring tables created by earlier builds to the current columns, in
    place and idempotently (each step runs only when still needed):

    - requests (seats amendment 2026-10-10): ``acked_at_ms`` becomes
      ``requested_at_ms`` and ``disclosure_version`` is dropped;
    - the managed record keeps only ``created_at_ms``: ``since_ms`` is
      renamed and ``invited_by`` dropped;
    - requests gain ``consented_ms``, when the account accepted management
      as it opened the invitation (nullable: earlier requests carry none);
    - invitations gain ``send_at_ms``, ``first_due_ms`` and ``joined_via``
      (nullable, so no row is rewritten) and the partial index of rows
      waiting to send, which is empty at this point;
    - managed records gain ``status`` (existing ones are ``managed``),
      ``joined_via``, ``joined_at_ms`` and the graduation columns, and their
      ledger ``detail``;
    - the ledger's ``user_id`` and ``via`` become nullable, for the
      course-level row of a control change: on Postgres in place, on SQLite
      (the local stack) by rebuilding the table once, rows kept, as SQLite
      cannot drop NOT NULL in place.
    """
    request = _columns(txn, "pangea_invitation_ack")
    if "acked_at_ms" in request and "requested_at_ms" not in request:
        txn.execute(
            "ALTER TABLE pangea_invitation_ack"
            " RENAME COLUMN acked_at_ms TO requested_at_ms"
        )
    if "disclosure_version" in request:
        txn.execute("ALTER TABLE pangea_invitation_ack DROP COLUMN disclosure_version")
    managed = _columns(txn, "pangea_managed_account")
    if "since_ms" in managed and "created_at_ms" not in managed:
        txn.execute(
            "ALTER TABLE pangea_managed_account RENAME COLUMN since_ms TO created_at_ms"
        )
    if "invited_by" in managed:
        txn.execute("ALTER TABLE pangea_managed_account DROP COLUMN invited_by")
    for table, column, kind in (
        ("pangea_seat_invitation", "send_at_ms", "BIGINT"),
        ("pangea_seat_invitation", "first_due_ms", "BIGINT"),
        ("pangea_seat_invitation", "joined_via", "TEXT"),
        ("pangea_invitation_ack", "consented_ms", "BIGINT"),
        ("pangea_managed_account", "status", "TEXT NOT NULL DEFAULT 'managed'"),
        ("pangea_managed_account", "joined_via", "TEXT"),
        ("pangea_managed_account", "joined_at_ms", "BIGINT"),
        ("pangea_managed_account", "graduated_by", "TEXT"),
        ("pangea_managed_account", "graduated_at_ms", "BIGINT"),
        ("pangea_managed_account", "graduation_seen_ms", "BIGINT"),
        ("pangea_managed_account_event", "detail", "TEXT"),
    ):
        existing = _columns(txn, table)
        # A table not created yet gets every column from its CREATE.
        if existing and column not in existing:
            # Every process runs this on first use; on Postgres one that loses the
            # race waits on the table lock and must then find the column added.
            postgres = isinstance(getattr(txn, "database_engine", None), PostgresEngine)
            txn.execute(
                f"ALTER TABLE {table} ADD COLUMN "
                + ("IF NOT EXISTS " if postgres else "")
                + f"{column} {kind}"
            )
    _ledger_course_rows(txn)
    txn.execute(
        "CREATE INDEX IF NOT EXISTS pangea_seat_invitation_due"
        " ON pangea_seat_invitation (send_at_ms)"
        " WHERE state = 'invited' AND send_at_ms IS NOT NULL"
    )


def _ledger_course_rows(txn: Any) -> None:
    """Make the ledger's ``user_id`` and ``via`` nullable where still NOT NULL."""
    if isinstance(getattr(txn, "database_engine", None), PostgresEngine):
        txn.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = current_schema()"
            " AND table_name = 'pangea_managed_account_event'"
            " AND column_name IN ('user_id', 'via') AND is_nullable = 'NO'"
        )
        for (column,) in txn.fetchall():
            txn.execute(
                "ALTER TABLE pangea_managed_account_event"
                f" ALTER COLUMN {column} DROP NOT NULL"
            )
        return
    txn.execute(
        "SELECT 1 FROM pragma_table_info('pangea_managed_account_event')"
        " WHERE name IN ('user_id', 'via') AND \"notnull\" = 1"
    )
    if not txn.fetchall():
        return
    create, index = MANAGED_EVENT_SCHEMA
    txn.execute(
        "ALTER TABLE pangea_managed_account_event"
        " RENAME TO pangea_managed_account_event_old"
    )
    # The old table's index keeps its name through the rename: drop it so the
    # current CREATE INDEX builds it on the new table.
    txn.execute("DROP INDEX IF EXISTS pangea_managed_account_event_room")
    txn.execute(create)
    txn.execute(
        "INSERT INTO pangea_managed_account_event"
        " (event_id, room_id, user_id, actor, action, via, ts_ms, detail)"
        " SELECT event_id, room_id, user_id, actor, action, via, ts_ms, detail"
        " FROM pangea_managed_account_event_old"
    )
    txn.execute("DROP TABLE pangea_managed_account_event_old")
    txn.execute(index)


def _suspension(txn: Any, user_id: str) -> Optional[Dict[str, Any]]:
    txn.execute(
        "SELECT course_room_id, actor, suspended_at_ms"
        " FROM pangea_managed_suspension WHERE user_id = ?",
        (user_id,),
    )
    raw = txn.fetchone()
    keys = ("room_id", "actor", "suspended_at_ms")
    return dict(zip(keys, raw)) if raw is not None else None


def _record(txn: Any, user_id: str, room_id: str) -> Optional[Dict[str, Any]]:
    txn.execute(
        _RECORD_SELECT + "WHERE user_id = ? AND course_room_id = ?",
        (user_id, room_id),
    )
    raw = txn.fetchone()
    return dict(zip(RECORD_COLUMNS, raw)) if raw is not None else None


def _ask(
    txn: Any,
    room_id: str,
    user_id: str,
    via: str,
    joined_at_ms: Optional[int],
    actor: str,
    now_ms: int,
    since: Optional[int],
) -> bool:
    """Ask one member (``ask``): a new ``asked`` record, or a managed one
    made before ``since`` (any, when None) made asked, with a
    ``management_asked`` row. Returns whether they were asked now."""
    txn.execute(
        "INSERT INTO pangea_managed_account (user_id, course_room_id,"
        " created_at_ms, status, joined_via, joined_at_ms)"
        " VALUES (?, ?, ?, 'asked', ?, ?)"
        " ON CONFLICT (user_id, course_room_id) DO NOTHING",
        (user_id, room_id, now_ms, via, joined_at_ms),
    )
    if txn.rowcount != 1:
        txn.execute(
            "UPDATE pangea_managed_account SET status = 'asked'"
            " WHERE user_id = ? AND course_room_id = ? AND status = 'managed'"
            " AND (? IS NULL OR created_at_ms < ?)",
            (user_id, room_id, since, since),
        )
    if txn.rowcount != 1:
        return False
    record_managed_event(
        txn,
        room_id=room_id,
        user_id=user_id,
        actor=actor,
        action=MANAGEMENT_ASKED,
        via=via,
        now_ms=now_ms,
    )
    return True


def _insert_managed(
    txn: Any,
    user_id: str,
    room_id: str,
    now_ms: int,
    *,
    actor: str,
    via: Optional[str],
    at: Optional[int] = None,
    start: bool = False,
) -> bool:
    """Insert the managed record if missing and, with ``start``, make an
    asked or declined one managed; only then write its ``management_started``
    event. ``start`` is a decision to manage: a new join of a Protected
    course, a new claim, an accepted ask or the team's; never a repair, which
    must not overrule an ask or a decline. ``via`` and ``at`` (when joined,
    default now) replace the record's when given. Returns whether management
    started."""
    joined_at = at if at is not None else now_ms
    txn.execute(
        "INSERT INTO pangea_managed_account (user_id, course_room_id,"
        " created_at_ms, status, joined_via, joined_at_ms)"
        " VALUES (?, ?, ?, 'managed', ?, ?)"
        " ON CONFLICT (user_id, course_room_id) DO NOTHING",
        (user_id, room_id, now_ms, via, joined_at),
    )
    if txn.rowcount != 1:
        if not start:
            return False
        txn.execute(
            "UPDATE pangea_managed_account SET status = 'managed',"
            " created_at_ms = ?, joined_via = COALESCE(?, joined_via),"
            " joined_at_ms = CASE WHEN ? IS NULL THEN joined_at_ms ELSE ? END"
            " WHERE user_id = ? AND course_room_id = ? AND status <> 'managed'",
            (now_ms, via, via, joined_at, user_id, room_id),
        )
        if txn.rowcount != 1:
            return False
    record = _record(txn, user_id, room_id)
    record_managed_event(
        txn,
        room_id=room_id,
        user_id=user_id,
        actor=actor,
        action=MANAGEMENT_STARTED,
        via=(record or {}).get("joined_via") or VIA_UNKNOWN,
        now_ms=now_ms,
    )
    return True


def _page(
    rows: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Optional[Tuple[int, str]]]:
    """A ledger page and the position after its last row when more follow."""
    if len(rows) <= EVENTS_PAGE:
        return rows, None
    page = rows[:EVENTS_PAGE]
    return page, (page[-1]["time_ms"], page[-1]["event_id"])
