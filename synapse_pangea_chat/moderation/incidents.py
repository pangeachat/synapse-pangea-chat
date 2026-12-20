"""The durable record of every safety incident, for the course's Safety page.

One row per incident in `pangea_safety_incidents`: a Tier 1 block, a Tier 2
verdict (removed, preserved, or flagged below its threshold and left up), a
report a learner filed in the app, or a display name refused because it reads
as self-harm (`name_checks`). A name incident belongs to no chat: its
`room_id` is None, and its courses are every course the learner is in.
Course admins read the rows for their course through
`GET /_synapse/client/pangea/v1/safety_incidents` (pangeachat/admin-dash#105).

Two principles, and every rule below follows from one of them:

- **Snapshot at the moment of the incident.** The sender, the full text and
  the courses the incident belongs to are captured once, when it happens, and
  never recomputed from Synapse. A learner leaving a course or a redaction
  being pruned cannot erase the evidence.
- **Moderation never waits on the record.** A block is refused and a
  redaction is sent first; the row is written after, with the final outcome,
  and retried if it fails. A row whose courses could not be looked up is
  written with none rather than not at all.

**Text and reasons are stored and never logged.** The table is read by course
admins behind an authorisation check; a log line is read by anybody with log
access, for months. Every log line here names the incident id, the room and
the site of a failure, never a word of the message or the reporter's reason.

**Course association is its own table.** `course_ids` on the incident row is
the record; `pangea_safety_incident_courses` is its index, written in the same
transaction, so the read endpoint answers "every incident of this course"
with an indexed join rather than a scan of a JSON column. Course ids are
frozen at the first write and never change, so the two cannot drift.

**Every write marks the forward outbox in the same transaction.** The
analytics forwarder (`analytics_forward`) pushes each changed incident to
admin-dash-api from `pangea_safety_incident_outbox`: one row per incident,
whose `revision` grows on every write and whose `dirty` says the current
revision is not yet acknowledged. Both write helpers (`_write_new`,
`_write_update`) mark it, so no write path can change an incident without the
mark, and a mark is never lost to a crash between the two (pangeachat/
admin-dash#300). A mark the ingest refused is `parked`: not re-sent every
step, but re-marked by the forwarder's reconciliation on start and daily.

**Placeholders are `?`**, for the reason in `moderation.disposition`: only
Synapse's Postgres engine rewrites them, and `%s` would fail on SQLite.

**The merge is computed in Python inside one transaction**, not in an
`ON CONFLICT DO UPDATE` expression. The rules - categories unioned, the score
kept at its maximum, the action moving only up, the outcome changing only on
an actual attempt - are easier to read, test and get right as a function, and
the read-modify-write is safe under Synapse's isolation: Postgres runs it at
REPEATABLE READ, so a concurrent writer to the same row fails with a
serialisation error that `runInteraction` retries, and SQLite has one writer.
"""

import hashlib
import json
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import attr
from synapse.storage.engines import PostgresEngine

from synapse_pangea_chat.schema_lock import lock_schema

INCIDENTS_TABLE = "pangea_safety_incidents"
INCIDENT_COURSES_TABLE = "pangea_safety_incident_courses"
INCIDENTS_META_TABLE = "pangea_safety_incidents_meta"
OUTBOX_TABLE = "pangea_safety_incident_outbox"

SOURCE_MODERATION = "moderation"
SOURCE_REPORT = "report"
#: A display name the name check refused because it reads as self-harm
#: (name-checks.instructions.md). No chat, no event; `text` is the name.
SOURCE_NAME = "name"

ACTION_BLOCKED = "blocked"
ACTION_REDACTED = "redacted"
ACTION_PRESERVED = "preserved"
ACTION_KEPT = "kept"
ACTION_REPORTED = "reported"

#: Whether a redaction was attempted and how it ended, independent of the
#: action. NULL (None here) means never attempted.
OUTCOME_PENDING = "pending"
OUTCOME_REMOVED = "removed"
OUTCOME_FAILED = "failed"
OUTCOME_SKIPPED = "skipped"
OUTCOME_UNKNOWN = "unknown"

#: The outcomes an actual attempt produces. `skipped` is not one of them: it
#: says a redaction was decided and then not sent, so it fills an empty
#: outcome and never overwrites what an earlier attempt established.
_ATTEMPT_OUTCOMES = frozenset(
    {OUTCOME_PENDING, OUTCOME_REMOVED, OUTCOME_FAILED, OUTCOME_UNKNOWN}
)

#: A Tier 2 action only ever moves UP this order. A later, milder verdict on
#: the same message cannot make it look less serious than it was, and a
#: preserve - a self-harm disclosure - outranks everything.
_ACTION_RANK = {ACTION_KEPT: 0, ACTION_REDACTED: 1, ACTION_PRESERVED: 2}

#: U+0000 cannot be stored in a PostgreSQL text column, so it is replaced with
#: U+2400 SYMBOL FOR NULL, which a reader sees as a visible marker. Everything
#: else is stored verbatim.
_NUL = "\x00"
_NUL_SYMBOL = "␀"


def nul_safe(value: Optional[str]) -> Optional[str]:
    """The text as stored: U+0000 replaced, nothing else touched."""
    if value is None:
        return None
    return value.replace(_NUL, _NUL_SYMBOL)


def mod_incident_id(event_id: str) -> str:
    return f"mod:{event_id}"


def report_incident_id(report_id: str) -> str:
    return f"report:{report_id}"


def name_incident_id(user_id: str, name: str, now_ms: int) -> str:
    """One incident per learner, name and UTC day: a learner who tries the
    same name again, or an app that retries the save, adds no second row to
    their teachers' page (the insert keeps the first). A digest, so the id -
    which is logged and sent - never carries the name."""
    day = now_ms // 86_400_000
    digest = hashlib.sha256(f"{user_id}\n{name}\n{day}".encode()).hexdigest()
    return f"name:{digest[:32]}"


@attr.s(auto_attribs=True, frozen=True, slots=True)
class Incident:
    """One row of `pangea_safety_incidents`.

    `course_ids` is None only in memory, for a row whose course lookup failed
    and is still to be retried; a row is never written without it.

    `room_id` is None only for a name incident (`SOURCE_NAME`), which no chat
    owns.
    """

    incident_id: str
    source: str
    action: str
    outcome: Optional[str]
    subject_id: Optional[str]
    reporter_id: Optional[str]
    room_id: Optional[str]
    event_id: Optional[str]
    course_ids: Optional[Tuple[str, ...]]
    categories: Tuple[str, ...]
    self_harm: bool
    rule: Optional[str]
    top_score: Optional[float]
    text: Optional[str]
    reason: Optional[str]
    created_ms: int
    updated_ms: int
    #: The room's readable name when the incident happened; see
    #: `moderation.room_names`. Same U+0000 rule as `text`.
    room_name: Optional[str] = None
    #: A private chat's joined members then, capped, and how many there were;
    #: both None for a named room or when not recorded. See
    #: `moderation.room_names`.
    room_members: Optional[Tuple[str, ...]] = None
    room_member_count: Optional[int] = None
    #: Which redaction attempt owns `outcome`. Internal: it is what stops a
    #: delayed result from one attempt overwriting a later attempt's. Minted
    #: by `new_attempt_id`, so it also says which process started it.
    attempt_id: Optional[str] = None
    #: What the row said before the current attempt began, so an attempt that
    #: is then not sent - declined, or abandoned at a cancellation - puts it
    #: back, ownership included. Internal.
    prior_outcome: Optional[str] = None
    prior_attempt_id: Optional[str] = None
    #: The stream position the incident's courses are read at, when they are
    #: still to be resolved. In memory only; never stored.
    as_of: Optional[int] = attr.ib(default=None, eq=False)

    def to_json(self) -> Dict[str, Any]:
        """The wire shape of the read endpoint's `Incident`.

        `course_ids` is deliberately absent: it names every course the
        subject belongs to, and a course admin reading one course's page has
        no business learning which others a learner is in.
        """
        return {
            "incident_id": self.incident_id,
            "source": self.source,
            "action": self.action,
            "outcome": self.outcome,
            "subject_id": self.subject_id,
            "reporter_id": self.reporter_id,
            "room_id": self.room_id,
            "room_name": self.room_name,
            "room_members": (
                None if self.room_members is None else list(self.room_members)
            ),
            "room_member_count": self.room_member_count,
            "event_id": self.event_id,
            "categories": list(self.categories),
            "self_harm": self.self_harm,
            "rule": self.rule,
            "top_score": self.top_score,
            "text": self.text,
            "reason": self.reason,
            "created_ms": self.created_ms,
            "updated_ms": self.updated_ms,
        }


#: This process's mark on the attempts it starts. The startup sweep settles a
#: `pending` row only when another process started its attempt: an attempt
#: this process started is live, and its own result is on its way.
BOOT_TOKEN = uuid.uuid4().hex


def new_attempt_id() -> str:
    return f"{BOOT_TOKEN}:{uuid.uuid4().hex}"


def started_by_this_process(attempt_id: Optional[str]) -> bool:
    return attempt_id is not None and attempt_id.startswith(f"{BOOT_TOKEN}:")


def merge_outcome(existing: Optional[str], new: Optional[str]) -> Optional[str]:
    """The outcome after a write that carries `new`.

    - `None` is "this write made no attempt", and changes nothing.
    - `removed` is final: the message is gone and nothing can say otherwise.
    - An actual attempt's result replaces whatever an earlier attempt left.
    - `skipped` fills an empty outcome only.

    Owner-accepted limit (moderation.instructions.md, "The Safety page's
    record"): rows from two attempts on one message are written detached and
    retried, so they are not ordered. If attempt A's send and its row write
    both fail and attempt B then records `unknown`, A's delayed retry can
    overwrite it with `failed`. Both mean "removal not confirmed". Revisit if
    the Safety page ever acts on the difference.
    """
    if new is None:
        return existing
    if existing == OUTCOME_REMOVED:
        return OUTCOME_REMOVED
    if new in _ATTEMPT_OUTCOMES:
        return new
    return existing if existing is not None else new


def merge_action(existing: str, new: str) -> str:
    """The higher of the two Tier 2 actions; any other action is kept."""
    old_rank = _ACTION_RANK.get(existing)
    new_rank = _ACTION_RANK.get(new)
    if old_rank is None or new_rank is None:
        return existing
    return new if new_rank > old_rank else existing


def _max_score(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)


def merge_incident(existing: Incident, new: Incident) -> Incident:
    """A repeat verdict on the same message: merge, never erase.

    The snapshot fields - subject, room, event, courses, text, the time it
    was first recorded - are the first write's and stay so. A text or a rule
    the first write did not have is filled in, never replaced.
    """
    categories = list(existing.categories)
    for category in new.categories:
        if category not in categories:
            categories.append(category)
    outcome = merge_outcome(existing.outcome, new.outcome)
    # The list and its count are one snapshot: never mixed across writes.
    members = (
        (existing.room_members, existing.room_member_count)
        if existing.room_members is not None
        else (new.room_members, new.room_member_count)
    )
    attempt = (existing.attempt_id, existing.prior_outcome, existing.prior_attempt_id)
    if new.outcome == OUTCOME_PENDING and outcome == OUTCOME_PENDING:
        # A new attempt begins and owns the outcome from here on; what the row
        # said before it is kept, to be put back if the attempt is not sent.
        attempt = (new.attempt_id, existing.outcome, existing.attempt_id)
    return attr.evolve(
        existing,
        action=merge_action(existing.action, new.action),
        outcome=outcome,
        attempt_id=attempt[0],
        prior_outcome=attempt[1],
        prior_attempt_id=attempt[2],
        categories=tuple(categories),
        self_harm=existing.self_harm or new.self_harm,
        top_score=_max_score(existing.top_score, new.top_score),
        text=existing.text if existing.text is not None else new.text,
        rule=existing.rule if existing.rule is not None else new.rule,
        room_name=(
            existing.room_name if existing.room_name is not None else new.room_name
        ),
        room_members=members[0],
        room_member_count=members[1],
    )


def _same_content(a: Incident, b: Incident) -> bool:
    return attr.evolve(a, updated_ms=0) == attr.evolve(b, updated_ms=0)


def next_updated_ms(previous: int, now_ms: int) -> int:
    """Strictly later than `previous`, so a mirror that keeps a row only when
    `updated_ms` grew never misses a change made in the same millisecond."""
    return max(now_ms, previous + 1)


# ---------------------------------------------------------------------------
# SQL. Literals, not formatted strings, for the reason in `disposition.py`.
# ---------------------------------------------------------------------------

# DOUBLE PRECISION rather than REAL for the score: on Postgres REAL is a
# four-byte float, which stores 0.9 as 0.899999976 - and the Safety page
# labels a score of 0.9 or more High.
_CREATE_INCIDENTS_SQL = """
    CREATE TABLE IF NOT EXISTS pangea_safety_incidents (
        incident_id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        action TEXT NOT NULL,
        outcome TEXT,
        subject_id TEXT,
        reporter_id TEXT,
        room_id TEXT,
        event_id TEXT,
        course_ids TEXT NOT NULL,
        categories TEXT NOT NULL,
        self_harm BOOLEAN NOT NULL,
        rule TEXT,
        top_score DOUBLE PRECISION,
        text TEXT,
        reason TEXT,
        created_ms BIGINT NOT NULL,
        updated_ms BIGINT NOT NULL,
        attempt_id TEXT,
        prior_outcome TEXT,
        prior_attempt_id TEXT,
        room_name TEXT,
        room_members TEXT,
        room_member_count BIGINT
    )
"""

_CREATE_COURSES_SQL = """
    CREATE TABLE IF NOT EXISTS pangea_safety_incident_courses (
        course_id TEXT NOT NULL,
        incident_id TEXT NOT NULL,
        PRIMARY KEY (course_id, incident_id)
    )
"""

_CREATE_META_SQL = """
    CREATE TABLE IF NOT EXISTS pangea_safety_incidents_meta (
        name TEXT PRIMARY KEY,
        done_ms BIGINT NOT NULL
    )
"""

_CREATE_OUTCOME_INDEX_SQL = """
    CREATE INDEX IF NOT EXISTS pangea_safety_incidents_outcome
    ON pangea_safety_incidents (outcome)
"""

# The forward outbox (module docstring). `dirty_since` orders the send, oldest
# change first, and is NULL whenever the row is not dirty.
_CREATE_OUTBOX_SQL = """
    CREATE TABLE IF NOT EXISTS pangea_safety_incident_outbox (
        incident_id TEXT PRIMARY KEY,
        revision BIGINT NOT NULL,
        dirty BOOLEAN NOT NULL,
        parked BOOLEAN NOT NULL,
        dirty_since BIGINT
    )
"""

# The forwarder probes this every step; it is empty when nothing is owed.
_CREATE_OUTBOX_INDEX_SQL = """
    CREATE INDEX IF NOT EXISTS pangea_safety_incident_outbox_dirty
    ON pangea_safety_incident_outbox (dirty_since, incident_id) WHERE dirty
"""

_SELECT_ONE_SQL = """
    SELECT incident_id, source, action, outcome, subject_id, reporter_id,
        room_id, event_id, course_ids, categories, self_harm, rule, top_score,
        text, reason, created_ms, updated_ms, attempt_id, prior_outcome,
        prior_attempt_id, room_name, room_members, room_member_count
    FROM pangea_safety_incidents
    WHERE incident_id = ?
"""

_INSERT_SQL = """
    INSERT INTO pangea_safety_incidents
        (incident_id, source, action, outcome, subject_id, reporter_id,
        room_id, event_id, course_ids, categories, self_harm, rule, top_score,
        text, reason, created_ms, updated_ms, attempt_id, prior_outcome,
        prior_attempt_id, room_name, room_members, room_member_count)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT (incident_id) DO NOTHING
"""

_INSERT_COURSE_SQL = """
    INSERT INTO pangea_safety_incident_courses (course_id, incident_id)
    VALUES (?, ?)
    ON CONFLICT (course_id, incident_id) DO NOTHING
"""

_UPDATE_SQL = """
    UPDATE pangea_safety_incidents
    SET action = ?, outcome = ?, categories = ?, self_harm = ?, rule = ?,
        top_score = ?, text = ?, updated_ms = ?, attempt_id = ?,
        prior_outcome = ?, prior_attempt_id = ?, room_name = ?,
        room_members = ?, room_member_count = ?
    WHERE incident_id = ?
"""

_SELECT_FOR_COURSE_SQL = """
    SELECT i.incident_id, i.source, i.action, i.outcome, i.subject_id,
        i.reporter_id, i.room_id, i.event_id, i.course_ids, i.categories,
        i.self_harm, i.rule, i.top_score, i.text, i.reason, i.created_ms,
        i.updated_ms, i.attempt_id, i.prior_outcome, i.prior_attempt_id,
        i.room_name, i.room_members, i.room_member_count
    FROM pangea_safety_incidents AS i
    INNER JOIN pangea_safety_incident_courses AS c
        ON c.incident_id = i.incident_id
    WHERE c.course_id = ?
    ORDER BY i.created_ms, i.incident_id
"""

_SELECT_PENDING_SQL = """
    SELECT incident_id, event_id, attempt_id FROM pangea_safety_incidents
    WHERE outcome = ?
"""

_SELECT_META_SQL = """
    SELECT done_ms FROM pangea_safety_incidents_meta WHERE name = ?
"""

_INSERT_META_SQL = """
    INSERT INTO pangea_safety_incidents_meta (name, done_ms) VALUES (?, ?)
    ON CONFLICT (name) DO NOTHING
"""

# A write: one more revision, dirty, unparked, the EARLIEST undelivered change
# kept. The booleans are parameters (TRUE, FALSE): SQLite before 3.23 has no
# boolean literals.
_MARK_OUTBOX_SQL = """
    INSERT INTO pangea_safety_incident_outbox
        (incident_id, revision, dirty, parked, dirty_since)
    VALUES (?, 1, ?, ?, ?)
    ON CONFLICT (incident_id) DO UPDATE SET
        revision = pangea_safety_incident_outbox.revision + 1,
        dirty = EXCLUDED.dirty,
        parked = EXCLUDED.parked,
        dirty_since = COALESCE(
            pangea_safety_incident_outbox.dirty_since, EXCLUDED.dirty_since
        )
"""

# The oldest marks with each incident as it is now. LEFT: a mark whose row is
# gone (never expected) is still read, so it can be cleared and not hold the
# backlog flag up for ever.
_SELECT_OUTBOX_SQL = """
    SELECT o.incident_id, o.revision,
        i.incident_id, i.source, i.action, i.outcome, i.subject_id,
        i.reporter_id, i.room_id, i.event_id, i.course_ids, i.categories,
        i.self_harm, i.rule, i.top_score, i.text, i.reason, i.created_ms,
        i.updated_ms, i.attempt_id, i.prior_outcome, i.prior_attempt_id,
        i.room_name, i.room_members, i.room_member_count
    FROM pangea_safety_incident_outbox AS o
    LEFT JOIN pangea_safety_incidents AS i ON i.incident_id = o.incident_id
    WHERE o.dirty
    ORDER BY o.dirty_since, o.incident_id
    LIMIT ?
"""

# An acknowledgement settles only the revision it sent: a write that landed
# while the send was in flight bumped the revision and stays dirty.
_SETTLE_OUTBOX_SQL = """
    UPDATE pangea_safety_incident_outbox
    SET dirty = ?, parked = ?, dirty_since = NULL
    WHERE incident_id = ? AND revision = ?
"""

# Reconciliation: every incident changed at or after the bound is marked again.
# The WHERE also settles SQLite's INSERT ... SELECT ... ON CONFLICT parse.
_REMARK_SINCE_SQL = """
    INSERT INTO pangea_safety_incident_outbox
        (incident_id, revision, dirty, parked, dirty_since)
    SELECT incident_id, 1, ?, ?, updated_ms FROM pangea_safety_incidents
    WHERE updated_ms >= ?
    ON CONFLICT (incident_id) DO UPDATE SET
        revision = pangea_safety_incident_outbox.revision + 1,
        dirty = EXCLUDED.dirty,
        parked = EXCLUDED.parked,
        dirty_since = COALESCE(
            pangea_safety_incident_outbox.dirty_since, EXCLUDED.dirty_since
        )
"""

# Reconciliation: every parked mark is offered once more, first in line.
_UNPARK_SQL = """
    UPDATE pangea_safety_incident_outbox
    SET revision = revision + 1, dirty = ?, parked = ?, dirty_since = 0
    WHERE parked
"""

#: The tables and indexes, in creation order.
CREATE_STATEMENTS = (
    _CREATE_INCIDENTS_SQL,
    _CREATE_COURSES_SQL,
    _CREATE_META_SQL,
    _CREATE_OUTCOME_INDEX_SQL,
    _CREATE_OUTBOX_SQL,
    _CREATE_OUTBOX_INDEX_SQL,
)

#: Every statement above, for the drift test.
STATEMENTS = CREATE_STATEMENTS + (
    _SELECT_ONE_SQL,
    _INSERT_SQL,
    _INSERT_COURSE_SQL,
    _UPDATE_SQL,
    _SELECT_FOR_COURSE_SQL,
    _SELECT_PENDING_SQL,
    _SELECT_META_SQL,
    _INSERT_META_SQL,
    _MARK_OUTBOX_SQL,
    _SELECT_OUTBOX_SQL,
    _SETTLE_OUTBOX_SQL,
    _REMARK_SINCE_SQL,
    _UNPARK_SQL,
)


def _row_to_incident(row: Sequence[Any]) -> Incident:
    return Incident(
        incident_id=row[0],
        source=row[1],
        action=row[2],
        outcome=row[3],
        subject_id=row[4],
        reporter_id=row[5],
        room_id=row[6],
        event_id=row[7],
        course_ids=tuple(json.loads(row[8])),
        categories=tuple(json.loads(row[9])),
        self_harm=bool(row[10]),
        rule=row[11],
        top_score=None if row[12] is None else float(row[12]),
        text=row[13],
        reason=row[14],
        created_ms=int(row[15]),
        updated_ms=int(row[16]),
        attempt_id=row[17],
        prior_outcome=row[18],
        prior_attempt_id=row[19],
        room_name=row[20],
        room_members=None if row[21] is None else tuple(json.loads(row[21])),
        room_member_count=None if row[22] is None else int(row[22]),
    )


def _insert_args(incident: Incident) -> Tuple[Any, ...]:
    return (
        incident.incident_id,
        incident.source,
        incident.action,
        incident.outcome,
        incident.subject_id,
        incident.reporter_id,
        incident.room_id,
        incident.event_id,
        json.dumps(list(incident.course_ids or ())),
        json.dumps(list(incident.categories)),
        bool(incident.self_harm),
        incident.rule,
        incident.top_score,
        nul_safe(incident.text),
        nul_safe(incident.reason),
        incident.created_ms,
        incident.updated_ms,
        incident.attempt_id,
        incident.prior_outcome,
        incident.prior_attempt_id,
        nul_safe(incident.room_name),
        _members_json(incident),
        incident.room_member_count,
    )


def _members_json(incident: Incident) -> Optional[str]:
    members = incident.room_members
    return None if members is None else json.dumps(list(members))


class IncidentStore:
    """Reads and writes `pangea_safety_incidents`."""

    def __init__(self, homeserver: Any) -> None:
        self._hs = homeserver
        self._table_ready = False

    def _pool(self) -> Any:
        return self._hs.get_datastores().main.db_pool

    def now_ms(self) -> int:
        return int(self._hs.get_clock().time_msec())

    async def ensure_table(self) -> None:
        if self._table_ready:
            return

        await self._pool().runInteraction(
            "pangea_safety_incidents_create_tables", create_tables
        )
        self._table_ready = True

    # ------------------------------------------------------------------
    # Writes. Each RAISES on failure: whether a failure is fatal to the
    # caller's next step - a redaction, a 200 - is the caller's decision.
    # ------------------------------------------------------------------

    async def insert(self, incident: Incident) -> Incident:
        """Write a new incident, or leave an existing one untouched.

        Returns the row as stored, which is the EXISTING row when there was
        one: a report retried with the same id is answered from the first
        write, and a backfill never overwrites a live verdict.
        """
        _require_courses(incident)
        await self.ensure_table()

        def _insert(txn: Any) -> Incident:
            txn.execute(_SELECT_ONE_SQL, (incident.incident_id,))
            row = txn.fetchone()
            if row is not None:
                return _row_to_incident(row)
            _write_new(txn, incident)
            return incident

        return await self._pool().runInteraction(
            "pangea_safety_incidents_insert", _insert
        )

    async def upsert_verdict(self, incident: Incident) -> Optional[str]:
        """Write a Tier 2 verdict, merging into any earlier one.

        Returns the outcome stored BEFORE this write, so a redaction that is
        then not sent can put back what an earlier attempt had established.
        """
        _require_courses(incident)
        await self.ensure_table()
        now_ms = self.now_ms()

        def _upsert(txn: Any) -> Optional[str]:
            txn.execute(_SELECT_ONE_SQL, (incident.incident_id,))
            row = txn.fetchone()
            if row is None:
                _write_new(txn, incident)
                return None
            existing = _row_to_incident(row)
            merged = merge_incident(existing, incident)
            if not _same_content(existing, merged):
                _write_update(txn, merged, next_updated_ms(existing.updated_ms, now_ms))
            return existing.outcome

        return await self._pool().runInteraction(
            "pangea_safety_incidents_upsert_verdict", _upsert
        )

    async def set_outcome(
        self,
        incident_id: str,
        outcome: str,
        *,
        attempt_id: Optional[str] = None,
        only_if: Optional[str] = None,
    ) -> bool:
        """Record how a redaction attempt ended.

        `removed` is final and is never replaced. `attempt_id` scopes the
        write to the attempt that still owns the row, and `only_if` to an
        outcome the row still has - which is what the startup sweep needs to
        settle a crashed attempt without touching a live one.

        Returns whether the row changed.
        """
        await self.ensure_table()
        now_ms = self.now_ms()

        def _set(txn: Any) -> bool:
            txn.execute(_SELECT_ONE_SQL, (incident_id,))
            row = txn.fetchone()
            if row is None:
                return False
            existing = _row_to_incident(row)
            if attempt_id is not None and existing.attempt_id != attempt_id:
                if (
                    existing.prior_attempt_id == attempt_id
                    and existing.prior_outcome != OUTCOME_REMOVED
                ):
                    # The owner a provisional attempt suspended: its result
                    # is what that attempt puts back if it is abandoned, so it
                    # is kept there rather than lost.
                    _write_update(
                        txn,
                        attr.evolve(existing, prior_outcome=outcome),
                        next_updated_ms(existing.updated_ms, now_ms),
                    )
                    return True
                # A later attempt owns the outcome now; this result is stale.
                return False
            if only_if is not None and existing.outcome != only_if:
                return False
            if existing.outcome == OUTCOME_REMOVED or existing.outcome == outcome:
                return False
            # The attempt has a result, so there is nothing left to put back:
            # the suspended owner's record goes, and its late result is stale.
            _write_update(
                txn,
                attr.evolve(
                    existing, outcome=outcome, prior_outcome=None, prior_attempt_id=None
                ),
                next_updated_ms(existing.updated_ms, now_ms),
            )
            return True

        return await self._pool().runInteraction(
            "pangea_safety_incidents_set_outcome", _set
        )

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    async def get(self, incident_id: str) -> Optional[Incident]:
        await self.ensure_table()

        def _get(txn: Any) -> Optional[Incident]:
            txn.execute(_SELECT_ONE_SQL, (incident_id,))
            row = txn.fetchone()
            return None if row is None else _row_to_incident(row)

        return await self._pool().runInteraction("pangea_safety_incidents_get", _get)

    async def for_course(self, course_id: str) -> List[Incident]:
        """Every incident whose courses include `course_id`, complete and in
        a stable order: `created_ms`, then `incident_id`."""
        await self.ensure_table()

        def _select(txn: Any) -> List[Incident]:
            txn.execute(_SELECT_FOR_COURSE_SQL, (course_id,))
            return [_row_to_incident(row) for row in txn.fetchall()]

        return await self._pool().runInteraction(
            "pangea_safety_incidents_for_course", _select
        )

    async def abandon_attempt(self, incident_id: str, attempt_id: str) -> bool:
        """An attempt that will not send: put back what the row said before
        it began - the earlier attempt's outcome AND its ownership, so that
        attempt's own late result can still land - or `skipped` when there
        was nothing. A no-op once another attempt owns the row, or once it
        says `removed`. Returns whether the row changed."""
        await self.ensure_table()
        now_ms = self.now_ms()

        def _abandon(txn: Any) -> bool:
            txn.execute(_SELECT_ONE_SQL, (incident_id,))
            row = txn.fetchone()
            if row is None:
                return False
            existing = _row_to_incident(row)
            if existing.attempt_id != attempt_id:
                return False
            if existing.outcome == OUTCOME_REMOVED:
                return False
            restored = attr.evolve(
                existing,
                outcome=(
                    existing.prior_outcome
                    if existing.prior_outcome is not None
                    else OUTCOME_SKIPPED
                ),
                attempt_id=existing.prior_attempt_id,
                prior_outcome=None,
                prior_attempt_id=None,
            )
            _write_update(txn, restored, next_updated_ms(existing.updated_ms, now_ms))
            return True

        return await self._pool().runInteraction(
            "pangea_safety_incidents_abandon_attempt", _abandon
        )

    async def pending(self) -> List[Tuple[str, Optional[str], Optional[str]]]:
        """`(incident_id, event_id, attempt_id)` of every row left
        `pending`."""
        await self.ensure_table()

        def _select(txn: Any) -> List[Tuple[str, Optional[str], Optional[str]]]:
            txn.execute(_SELECT_PENDING_SQL, (OUTCOME_PENDING,))
            return [(row[0], row[1], row[2]) for row in txn.fetchall()]

        return await self._pool().runInteraction(
            "pangea_safety_incidents_pending", _select
        )

    async def is_done(self, name: str) -> bool:
        await self.ensure_table()

        def _select(txn: Any) -> bool:
            txn.execute(_SELECT_META_SQL, (name,))
            return txn.fetchone() is not None

        return await self._pool().runInteraction(
            "pangea_safety_incidents_meta_read", _select
        )

    async def mark_done(self, name: str) -> None:
        await self.ensure_table()
        now_ms = self.now_ms()

        def _insert(txn: Any) -> None:
            txn.execute(_INSERT_META_SQL, (name, now_ms))

        await self._pool().runInteraction("pangea_safety_incidents_meta_write", _insert)


def _require_courses(incident: Incident) -> None:
    if incident.course_ids is None:
        # A programming error rather than a data one: the caller resolves the
        # courses first, and a row written with none would reach no Safety
        # page while looking recorded.
        raise ValueError("an incident is never written before its courses")


def _execute_private(txn: Any, sql: str, args: Tuple[Any, ...]) -> None:
    """Run a statement whose arguments carry message text or a reason.

    Below Synapse's `LoggingTransaction`, on the cursor it wraps: that
    wrapper logs every statement's arguments to `synapse.storage.SQL` at
    DEBUG, which would put a learner's message and a reporter's reason into
    the homeserver log of any deployment that turns SQL logging up. The
    parameter style is converted exactly as the wrapper converts it.
    """
    engine = txn.database_engine
    failure: Optional[BaseException] = None
    try:
        txn.txn.execute(engine.convert_param_style(sql), args)
        return
    except Exception as exc:
        if engine.is_deadlock(exc) or isinstance(exc, engine.module.OperationalError):
            # Synapse retries these, and needs the driver's own exception to
            # do it. Neither carries a row: a serialisation failure names no
            # values, and an operational error is about the connection.
            raise
        failure = exc
    # Anything else is replaced by its type name, raised OUTSIDE the handler
    # so the driver's exception is not attached as context. A constraint
    # failure's message can quote the whole failing row ("Failing row
    # contains ..."), and Synapse logs a failed transaction's exception
    # message to `synapse.storage.txn`.
    raise IncidentWriteError(type(failure).__name__)


class IncidentWriteError(Exception):
    """A write of an incident failed. Carries the driver's exception TYPE and
    nothing else, because the driver's message can quote the row."""


def create_tables(txn: Any) -> None:
    """Every table of the record, the forward outbox included. Idempotent; the
    forwarder runs it too, so it never reads a table that is not there yet."""
    lock_schema(txn)
    for sql in CREATE_STATEMENTS:
        txn.execute(sql)
    postgres = isinstance(getattr(txn, "database_engine", None), PostgresEngine)
    existing = _columns(txn, INCIDENTS_TABLE, postgres)
    for column, kind in ADDED_COLUMNS:
        if column in existing:
            continue
        # Every process runs this on first use; on Postgres one that loses the
        # race waits on the table lock and must then find the column added.
        txn.execute(
            f"ALTER TABLE {INCIDENTS_TABLE} ADD COLUMN "
            + ("IF NOT EXISTS " if postgres else "")
            + f"{column} {kind}"
        )
    if _room_id_required(txn, postgres):
        _allow_no_room(txn, postgres)


#: Columns added after the table first shipped: a table created before them
#: gets them here, one created since has them from its CREATE.
ADDED_COLUMNS = (("room_members", "TEXT"), ("room_member_count", "BIGINT"))

#: Every column, in table order, for the SQLite rebuild in `_allow_no_room`.
_ALL_COLUMNS = (
    "incident_id, source, action, outcome, subject_id, reporter_id, room_id, "
    "event_id, course_ids, categories, self_harm, rule, top_score, text, "
    "reason, created_ms, updated_ms, attempt_id, prior_outcome, "
    "prior_attempt_id, room_name, room_members, room_member_count"
)


def _room_id_required(txn: Any, postgres: bool) -> bool:
    """Whether `room_id` is still NOT NULL, as it was before name incidents,
    which belong to no chat."""
    if postgres:
        txn.execute(
            "SELECT is_nullable FROM information_schema.columns"
            " WHERE table_schema = current_schema() AND table_name = ?"
            " AND column_name = 'room_id'",
            (INCIDENTS_TABLE,),
        )
        row = txn.fetchone()
        return row is not None and row[0] == "NO"
    txn.execute(
        "SELECT \"notnull\" FROM pragma_table_info(?) WHERE name = 'room_id'",
        (INCIDENTS_TABLE,),
    )
    row = txn.fetchone()
    return row is not None and bool(row[0])


def _allow_no_room(txn: Any, postgres: bool) -> None:
    """Drop NOT NULL from `room_id` on a table created before name incidents.

    Postgres does it in place, and the check above keeps every later start
    from taking the table lock again. SQLite cannot alter a column, so the
    table is rebuilt from the current CREATE: renamed, created, copied and
    the old one dropped, with the outcome index (dropped with it) made again.
    """
    if postgres:
        txn.execute(f"ALTER TABLE {INCIDENTS_TABLE} ALTER COLUMN room_id DROP NOT NULL")
        return
    old = f"{INCIDENTS_TABLE}_before_names"
    txn.execute(f"ALTER TABLE {INCIDENTS_TABLE} RENAME TO {old}")
    txn.execute(_CREATE_INCIDENTS_SQL)
    txn.execute(
        f"INSERT INTO {INCIDENTS_TABLE} ({_ALL_COLUMNS}) SELECT {_ALL_COLUMNS} FROM {old}"
    )
    txn.execute(f"DROP TABLE {old}")
    txn.execute(_CREATE_OUTCOME_INDEX_SQL)


def _columns(txn: Any, table: str, postgres: bool) -> Set[str]:
    if postgres:
        txn.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = current_schema() AND table_name = ?",
            (table,),
        )
    else:
        txn.execute("SELECT name FROM pragma_table_info(?)", (table,))
    return {row[0] for row in txn.fetchall()}


def _mark_outbox(txn: Any, incident_id: str, changed_ms: int) -> None:
    txn.execute(_MARK_OUTBOX_SQL, (incident_id, True, False, changed_ms))


def _write_new(txn: Any, incident: Incident) -> None:
    _execute_private(txn, _INSERT_SQL, _insert_args(incident))
    for course_id in incident.course_ids or ():
        txn.execute(_INSERT_COURSE_SQL, (course_id, incident.incident_id))
    _mark_outbox(txn, incident.incident_id, incident.updated_ms)


def _write_update(txn: Any, incident: Incident, updated_ms: int) -> None:
    _execute_private(
        txn,
        _UPDATE_SQL,
        (
            incident.action,
            incident.outcome,
            json.dumps(list(incident.categories)),
            bool(incident.self_harm),
            incident.rule,
            incident.top_score,
            nul_safe(incident.text),
            updated_ms,
            incident.attempt_id,
            incident.prior_outcome,
            incident.prior_attempt_id,
            nul_safe(incident.room_name),
            _members_json(incident),
            incident.room_member_count,
            incident.incident_id,
        ),
    )
    _mark_outbox(txn, incident.incident_id, updated_ms)


# ---------------------------------------------------------------------------
# The forward outbox, read and settled by `analytics_forward` inside its own
# transactions. Plain functions over a transaction, so the forwarder can put
# the read in the same interaction as its profile read and the settle in the
# same one as its cursor.
# ---------------------------------------------------------------------------


@attr.s(auto_attribs=True, frozen=True, slots=True)
class OutboxEntry:
    """A dirty mark, with the incident as it is now (None: the row is gone)."""

    incident_id: str
    revision: int
    incident: Optional[Incident]


def read_outbox(txn: Any, limit: int) -> Tuple[List[OutboxEntry], bool]:
    """The ``limit`` oldest dirty marks, and whether more are dirty."""
    txn.execute(_SELECT_OUTBOX_SQL, (limit + 1,))
    rows = txn.fetchall()
    entries = [
        OutboxEntry(
            incident_id=str(row[0]),
            revision=int(row[1]),
            incident=None if row[2] is None else _row_to_incident(row[2:]),
        )
        for row in rows[:limit]
    ]
    return entries, len(rows) > limit


def settle_outbox(
    txn: Any,
    accepted: Iterable[Tuple[str, int]],
    parked: Iterable[Tuple[str, int]],
) -> None:
    """After an acknowledgement: clear what the ingest stored, park what it
    refused, each only at the revision that was sent."""
    for incident_id, revision in accepted:
        txn.execute(_SETTLE_OUTBOX_SQL, (False, False, incident_id, revision))
    for incident_id, revision in parked:
        txn.execute(_SETTLE_OUTBOX_SQL, (False, True, incident_id, revision))


def remark_outbox(txn: Any, since_ms: Optional[int]) -> None:
    """Mark again every incident changed at or after ``since_ms`` (every
    incident when None), and every parked one."""
    bound = since_ms if since_ms is not None else -(2**62)
    txn.execute(_REMARK_SINCE_SQL, (True, False, bound))
    txn.execute(_UNPARK_SQL, (True, False))


def unique(values: Iterable[str]) -> Tuple[str, ...]:
    """In first-seen order, each once."""
    seen: List[str] = []
    for value in values:
        if value not in seen:
            seen.append(value)
    return tuple(seen)
