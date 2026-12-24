"""Server-admin reads of how each activity is used, for the CMS: whether any
session room or course Can-Do list names it (the delete check), and its play
and completion totals; and whether any course names a Can-Do (its delete
check).

Design: activity-usage.instructions.md.

- ``GET /_synapse/client/pangea/v1/activity_usage/in_use?activity_id=``: how
  many session rooms, and how many course Can-Do lists, name one activity,
  read live.
- ``GET /_synapse/client/pangea/v1/activity_usage/can_do_in_use?can_do_id=``:
  how many course Can-Do lists name one Can-Do, read live.
- ``GET /_synapse/client/pangea/v1/activity_usage/changes?since=``: the whole
  totals of every activity whose sessions changed after a cursor; or
  ``resync`` when there is no cursor or it no longer fits.
- ``GET /_synapse/client/pangea/v1/activity_usage/activities?after=``: every
  activity's whole totals, paged by activity id, for a start-over.

Every answer holds activity or Can-Do ids, counts, sums and times only: never a Matrix
id, a room id, a room name or a message.

A session room everyone has left keeps counting: when the server leaves it,
the module keeps a copy of its last plan, seats and summaries, and forgets
the copy only once the room is purged from Synapse's ``rooms`` table. A course
space keeps the activities and Can-Dos of its last Can-Do list and pins the
same way.

PostgreSQL only: the reads use its JSON functions and advisory locks. On
SQLite they are not registered, and registration logs an error.

The cursor is quest_courses' own (its doc, "Space changes, from a cursor"):
the same format, the same fit test and the same paging over Synapse's
``current_state_delta_stream``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from synapse.api.errors import (
    AuthError,
    InvalidClientCredentialsError,
    InvalidClientTokenError,
    MissingClientTokenError,
)
from synapse.http import server
from synapse.http.server import respond_with_json
from synapse.http.site import SynapseRequest
from synapse.logging.context import run_in_background
from synapse.module_api import ModuleApi
from synapse.storage.database import make_in_list_sql_clause
from synapse.storage.engines import PostgresEngine
from synapse.storage.engines._base import IsolationLevel
from twisted.web.resource import Resource

from synapse_pangea_chat.bot_user_ids import is_probable_bot_user_id
from synapse_pangea_chat.quest_courses.quest_courses import (
    CHANGE_WINDOW,
    ChangePage,
    _page,
    cursor_is_current,
    format_cursor,
    page_changes,
    parse_cursor,
    state_lost_before,
    state_lost_before_txn,
)
from synapse_pangea_chat.schema_lock import lock_schema

logger = logging.getLogger("synapse.module.synapse_pangea_chat.activity_usage")

PATH = "/_synapse/client/pangea/v1/activity_usage/"

PLAN_TYPE = "pangea.activity_plan"
ROLES_TYPE = "pangea.activity_roles"
SUMMARY_TYPE = "pangea.activity_summary"
# What a course space says about its own Can-Do list (client
# ``CourseListRules``): its list (shape: email_invite/course_missions.py) and,
# for a course with no valid list, the teacher-mode pins.
COURSE_LIST_TYPE = "pangea.course_missions"
TEACHER_MODE_TYPE = "pangea.teacher_mode"
LIST_TYPES = (COURSE_LIST_TYPE, TEACHER_MODE_TYPE)
# The state key of the room's shared use (client#9246).
ROOM_SLOT = "analytics"
# The state key prefix of one learner's own use (client#9710).
LEARNER_SLOT_PREFIX = "analytics:"
# The construct types the app's card reads (client ``ConstructTypeEnum``).
CARD_TYPES = ("vocab", "morph")

DEFAULT_LIMIT = 200
MAX_LIMIT = 1000


# --------------------------------------------------------------------------
# Pure decisions
# --------------------------------------------------------------------------


@dataclass
class Session:
    """What the totals need of one session room's current state. ``summaries``
    maps each ``pangea.activity_summary`` state key to its whole event."""

    plan: Mapping[str, Any]
    roles: Optional[Mapping[str, Any]] = None
    roles_ts: Optional[int] = None
    summaries: Dict[str, Mapping[str, Any]] = field(default_factory=dict)
    # Everyone who has ever joined the room. A seat whose holder never
    # joined (placed ahead of a join that then failed) is not a learner's.
    joined: FrozenSet[str] = frozenset()
    # Only for the once-per-room log of a summary the app cannot read.
    room: str = ""


def _int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _learner_seats(
    roles: Optional[Mapping[str, Any]], joined: FrozenSet[str]
) -> Dict[str, Mapping[str, Any]]:
    """Each learner's seat, by learner: a seat held by someone who joined the
    room. The bot is never a learner. A learner holding two seats counts
    once, at the furthest either reached."""
    seats = roles.get("roles") if isinstance(roles, Mapping) else None
    out: Dict[str, Mapping[str, Any]] = {}
    if not isinstance(seats, Mapping):
        return out
    for seat in seats.values():
        if not isinstance(seat, Mapping):
            continue
        user = seat.get("user_id", seat.get("userId"))
        if (
            not isinstance(user, str)
            or user not in joined
            or is_probable_bot_user_id(user)
        ):
            continue
        if user not in out or _progress(seat) > _progress(out[user]):
            out[user] = seat
    return out


def _progress(seat: Mapping[str, Any]) -> int:
    return 2 if _completed(seat) else 1 if _finished(seat) else 0


def _finished(seat: Mapping[str, Any]) -> bool:
    return bool(seat.get("finished_at") or seat.get("finishedAt"))


def _completed(seat: Mapping[str, Any]) -> bool:
    """Finished and saved. "Wait, I'm not done" clears the finished time, so a
    reopened seat stops counting."""
    return _finished(seat) and bool(seat.get("archived_at") or seat.get("archivedAt"))


class Card:
    __slots__ = ("xp", "vocab_words")

    def __init__(self, xp: int, vocab_words: int) -> None:
        self.xp = xp
        self.vocab_words = vocab_words


class _Unreadable(Exception):
    """A use the app's ``fromJson`` throws on: it then shows no card from
    the whole map the use is in."""


def _construct_key(entry: Any) -> Tuple[str, int]:
    """One use as the app reads it (client ``ConstructIdentifier.fromJson``
    and ``ConstructUsage``): its key, ``ConstructIdentifier.string``, and its
    XP."""
    if not isinstance(entry, Mapping):
        raise _Unreadable()
    kind = entry.get("type")
    lemma = entry.get("lemma")
    if kind not in CARD_TYPES or not isinstance(lemma, str):
        raise _Unreadable()
    # ``json['cat'] ?? json['categories']``; a list gives its first item,
    # which must be text or null; any other value is no category.
    category = entry.get("cat")
    if category is None:
        category = entry.get("categories")
    if isinstance(category, list):
        if not category:
            raise _Unreadable()
        category = category[0]
        if category is not None and not isinstance(category, str):
            raise _Unreadable()
    if not isinstance(category, str) or category == "":
        category = "other"
    # ``as int? ?? 0``: null is 0, anything but a whole number throws.
    points = entry.get("times_used")
    if points is None:
        points = 0
    if _int(points) is None:
        raise _Unreadable()
    return f"{lemma}:{kind}-{category}".lower(), points


def _card(uses: Any) -> Card:
    if not isinstance(uses, list):
        raise _Unreadable()
    # The app keys each use by ``ConstructIdentifier.string``, so a later use
    # with the same key replaces an earlier one, XP included.
    by_key: Dict[str, Tuple[int, str]] = {}
    for entry in uses:
        key, points = _construct_key(entry)
        by_key[key] = (points, entry["type"])
    words = sum(1 for _, kind in by_key.values() if kind == "vocab")
    return Card(sum(points for points, _ in by_key.values()), words)


# Rooms whose unreadable summary is already reported in this process, by a
# hash of the room id: every read that touches the room would otherwise
# report it again. Only rooms with a bad summary are added, so it stays small.
_REPORTED_UNREADABLE: Set[str] = set()


def _report_unreadable(room: str) -> None:
    key = hashlib.sha256(room.encode("utf-8")).hexdigest()[:12]
    if key in _REPORTED_UNREADABLE:
        return
    _REPORTED_UNREADABLE.add(key)
    # The app shows no card from this map either (and reports it); here the
    # completions it covers are counted as not measured.
    logger.error(
        "activity_usage: a summary the app cannot read (room hash %s); its "
        "completions count as not measured",
        key,
    )


def cards(raw: Any, room: str = "") -> Optional[Dict[str, Card]]:
    """A whole ``{learner: uses}`` map read as the app's end-of-session card
    reads it (client ``ActivitySummaryAnalyticsModel.fromJson``): XP is the
    ``times_used`` of each different construct, vocabulary words the
    different vocab constructs. One use the app cannot read fails the map,
    and so every card in it. ``None`` when there is no map, or one the app
    cannot read."""
    if not isinstance(raw, Mapping):
        return None
    try:
        return {user: _card(uses) for user, uses in raw.items()}
    except _Unreadable:
        _report_unreadable(room)
        return None


def learner_card(
    summaries: Mapping[str, Mapping[str, Any]], user: str, room: str = ""
) -> Optional[Card]:
    """A learner's end-of-session card, as the app picks it
    (``activitySummaryAnalytics``): their own slot, written by themself; else
    the room's shared slot when the app can read it; else, in a room older
    than the shared slot, the newest per-language summary whose map names
    them and can be read. The app picks the older summary by the viewer's own
    language; with no viewer, the newest stands in."""
    own = summaries.get(LEARNER_SLOT_PREFIX + user)
    if own is not None and own.get("sender") == user:
        mine = cards(own.get("content"), room)
        if mine is not None and user in mine:
            return mine[user]
    shared = summaries.get(ROOM_SLOT)
    if shared is not None:
        everyone = cards(shared.get("content"), room)
        if everyone is not None:
            return everyone.get(user)
    newest: Optional[Tuple[int, Card]] = None
    for key, event in summaries.items():
        if key == ROOM_SLOT or key.startswith(LEARNER_SLOT_PREFIX):
            continue
        content = event.get("content")
        analytics = content.get("analytics") if isinstance(content, Mapping) else None
        older = cards(analytics, room)
        if older is None or user not in older:
            continue
        ts = _int(event.get("origin_server_ts")) or 0
        if newest is None or ts > newest[0]:
            newest = (ts, older[user])
    return newest[1] if newest else None


def activity_totals(activity_id: str, sessions: Iterable[Session]) -> Dict[str, Any]:
    """One activity's whole totals over every session room that names it."""
    session_rooms = started = finished = completions = 0
    measured = xp = vocab_words = 0
    learners: Set[str] = set()
    courses: Set[str] = set()
    last_played: Optional[int] = None
    for session in sessions:
        session_rooms += 1
        course = session.plan.get("source_course_id")
        if isinstance(course, str) and course:
            courses.add(course)
        seats = _learner_seats(session.roles, session.joined)
        if seats:
            started += 1
            # Only a session a learner played: a seat the bot alone holds is
            # not play. Any later write to the seats moves it, the bot's
            # included.
            if session.roles_ts is not None:
                last_played = max(last_played or 0, session.roles_ts)
        for user, seat in seats.items():
            if _finished(seat):
                finished += 1
            if not _completed(seat):
                continue
            completions += 1
            learners.add(user)
            card = learner_card(session.summaries, user, session.room)
            if card is not None:
                measured += 1
                xp += card.xp
                vocab_words += card.vocab_words
    return {
        "activity_id": activity_id,
        "session_rooms": session_rooms,
        "sessions_started": started,
        "learners_finished": finished,
        "completions": completions,
        "distinct_learners": len(learners),
        "courses": len(courses),
        "last_played_ms": last_played,
        "completions_with_summary": measured,
        "summary_xp_sum": xp,
        "vocab_words_sum": vocab_words,
    }


# --------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------


# A NUL or surrogate escape in event JSON text, not one escaped itself: an
# even run of backslashes before it, after the start or another character.
# Both halves of a valid pair (any emoji, as Synapse stores JSON ASCII-only)
# match too and become ``__``: harmless, as activity ids are ASCII. A NUL
# inside an id becomes ``_``, so such an id counts as its rewritten form.
_ODD_ESCAPE = r"(^|[^\\])((\\\\)*)\\u(0000|[dD][89a-fA-F][0-9a-fA-F][0-9a-fA-F])"


def _jsonb(column: str) -> str:
    """Event JSON text as ``jsonb``. Postgres refuses a NUL or a lone
    surrogate escape in any JSON it reads, and Synapse stores what clients
    send, so each such escape (paired surrogates too) becomes ``_`` first: one odd event must not
    stop every read. Twice, since a match takes the character before it and
    so skips an escape that directly follows another."""

    def once(text: str) -> str:
        return f"regexp_replace({text}, '{_ODD_ESCAPE}', '\\1\\2_', 'g')"

    return (
        f"(CASE WHEN {column} ~ '{_ODD_ESCAPE}' THEN {once(once(column))} "
        f"ELSE {column} END)::jsonb"
    )


_ACTIVITY_ID_SQL = f"{_jsonb('ej.json')} -> 'content' ->> 'activity_id'"


# The module's own record of which activity each session room's plan names,
# so no read scans every room's state: Synapse has no index on a plan's
# activity id, nor on the session room type (``room_stats_state.room_type``
# is unindexed, and older session rooms carry none). Kept current from
# Synapse's record of state changes before every read, and rebuilt whole
# when that record no longer reaches back to where it stopped.
_CREATE_SESSION_ROOMS_SQL = """
    CREATE TABLE IF NOT EXISTS pangea_activity_session_room (
        room_id TEXT PRIMARY KEY,
        activity_id TEXT NOT NULL
    )
"""
_CREATE_SESSION_ROOMS_INDEX_SQL = """
    CREATE INDEX IF NOT EXISTS pangea_activity_session_room_activity
    ON pangea_activity_session_room (activity_id)
"""
CREATE_TYPE = "m.room.create"

# A copy of each session room the server has left (its last local member
# left, so Synapse dropped its current state): the room's last plan, seats,
# summaries and everyone who ever joined, as JSON. Its totals keep counting
# until the room is purged; the reads join ``rooms``, so a purged room drops
# out at once. It holds Matrix ids, as the state it copies does, and never
# returns them.
_CREATE_KEPT_SQL = """
    CREATE TABLE IF NOT EXISTS pangea_activity_session_room_kept (
        room_id TEXT PRIMARY KEY,
        activity_id TEXT NOT NULL,
        session TEXT NOT NULL
    )
"""
_CREATE_KEPT_INDEX_SQL = """
    CREATE INDEX IF NOT EXISTS pangea_activity_session_room_kept_activity
    ON pangea_activity_session_room_kept (activity_id)
"""
# Kept rooms not yet purged.
_KEPT_SQL = (
    "pangea_activity_session_room_kept k "
    "INNER JOIN rooms ON rooms.room_id = k.room_id"
)
# How many left rooms one statement copies.
_KEEP_BATCH = 500
# Which activities each course space's Can-Do list (or teacher-mode pins)
# names, shown or removed: one row per space, state type and activity. Kept
# current from the state-change record from its own position, apart from the
# session rooms', so a reader running older module code, which moves only that
# one, never leaves list changes unread. A list the space no longer holds (the
# server left the space, or a state reset dropped it) keeps the rows of its
# last version: the delete check must refuse when in doubt. The reads join
# ``rooms``, so a purged space counts for nothing; a whole build deletes its
# rows.
_CREATE_COURSE_LISTS_SQL = """
    CREATE TABLE IF NOT EXISTS pangea_activity_course_list (
        room_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        activity_id TEXT NOT NULL,
        PRIMARY KEY (room_id, kind, activity_id)
    )
"""
_CREATE_COURSE_LISTS_INDEX_SQL = """
    CREATE INDEX IF NOT EXISTS pangea_activity_course_list_activity
    ON pangea_activity_course_list (activity_id)
"""
_CREATE_COURSE_LIST_POSITION_SQL = """
    CREATE TABLE IF NOT EXISTS pangea_activity_course_list_position (
        lock CHAR(1) NOT NULL DEFAULT 'X' UNIQUE CHECK (lock = 'X'),
        position BIGINT NOT NULL
    )
"""
# Which Can-Dos the same lists and pins name, kept the same way. Apart from
# the activities, with its own position: a server that already holds the
# activity record builds this one whole on its first read, and a reader on
# older module code, which moves only the activity record's position, never
# leaves this one's changes unread.
_CREATE_CAN_DO_LISTS_SQL = """
    CREATE TABLE IF NOT EXISTS pangea_can_do_course_list (
        room_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        can_do_id TEXT NOT NULL,
        PRIMARY KEY (room_id, kind, can_do_id)
    )
"""
_CREATE_CAN_DO_LISTS_INDEX_SQL = """
    CREATE INDEX IF NOT EXISTS pangea_can_do_course_list_can_do
    ON pangea_can_do_course_list (can_do_id)
"""
_CREATE_CAN_DO_LIST_POSITION_SQL = """
    CREATE TABLE IF NOT EXISTS pangea_can_do_course_list_position (
        lock CHAR(1) NOT NULL DEFAULT 'X' UNIQUE CHECK (lock = 'X'),
        position BIGINT NOT NULL
    )
"""
SESSION_POSITION = "pangea_activity_session_room_position"


def _array(expr: str, key: str) -> str:
    return (
        f"CASE WHEN jsonb_typeof({expr} -> '{key}') = 'array' "
        f"THEN {expr} -> '{key}' ELSE '[]'::jsonb END"
    )


def _activity_ids_sql(kind: str) -> str:
    """The activity ids one state type names, from ``c``, its content as
    ``jsonb``. Read loosely, unlike the app's strict parse
    (client ``CourseMissionsEvent.tryParse``): an id counts wherever it sits
    in that shape, whoever sent the event and whatever else in it the app
    would refuse, because the delete check refuses when in doubt and a list
    the app refuses today is one an edit can make valid again."""
    if kind == COURSE_LIST_TYPE:
        # Each Can-Do's shown and hidden ids, and each removed Can-Do's ids.
        return " UNION ALL ".join(
            f"SELECT a.id FROM jsonb_array_elements({_array('c', outer)}) m, "
            f"jsonb_array_elements({_array('m.value', inner)}) a(id)"
            for outer, inner in (
                ("missions", "activity_ids"),
                ("missions", "removed_activity_ids"),
                ("removed_missions", "activity_ids"),
            )
        )
    # The ids pinned under each Can-Do.
    pins = "c -> 'pinned_activities_by_objective'"
    return (
        f"SELECT a.id FROM jsonb_each(CASE WHEN jsonb_typeof({pins}) = 'object' "
        f"THEN {pins} ELSE '{{}}'::jsonb END) p, "
        "jsonb_array_elements(CASE WHEN jsonb_typeof(p.value) = 'array' "
        "THEN p.value ELSE '[]'::jsonb END) a(id)"
    )


def _can_do_ids_sql(kind: str) -> str:
    """The Can-Do ids one state type names, read as loosely as
    ``_activity_ids_sql`` reads activities."""
    if kind == COURSE_LIST_TYPE:
        # Each Can-Do shown, and each the teacher removed, which can be put
        # back.
        return " UNION ALL ".join(
            f"SELECT m.value -> 'lo_id' FROM jsonb_array_elements({_array('c', key)}) m"
            for key in ("missions", "removed_missions")
        )
    # Each Can-Do with pins, whatever they hold.
    pins = "c -> 'pinned_activities_by_objective'"
    return (
        f"SELECT to_jsonb(p.key) FROM jsonb_each(CASE WHEN jsonb_typeof({pins}) = "
        f"'object' THEN {pins} ELSE '{{}}'::jsonb END) p"
    )


@dataclass(frozen=True)
class ListRecord:
    """One record of what course lists and pins name: its table, the id
    column, the table holding its position, and how the ids are read from a
    state type's content."""

    table: str
    column: str
    position: str
    label: str
    ids_sql: Callable[[str], str]


ACTIVITY_LISTS = ListRecord(
    table="pangea_activity_course_list",
    column="activity_id",
    position="pangea_activity_course_list_position",
    label="course list",
    ids_sql=_activity_ids_sql,
)
CAN_DO_LISTS = ListRecord(
    table="pangea_can_do_course_list",
    column="can_do_id",
    position="pangea_can_do_course_list_position",
    label="course list Can-Do",
    ids_sql=_can_do_ids_sql,
)


# Only ids shaped like CMS ids (``listable``): the CMS asks about no other,
# and anything else (a long text) could not be indexed. A bounded repeat in a
# Postgres pattern costs about as much as the rest of the read, so the length
# is checked apart.
_LISTABLE_SQL = "x.named ~ '^[A-Za-z0-9_.-]+$' AND length(x.named) <= 128"


def _insert_list_ids_txn(
    txn: Any, record: ListRecord, kind: str, source: str, args: Sequence[Any] = ()
) -> None:
    """Insert the ids each ``(room_id, event json text)`` row of ``source``
    (with its ``args``) names into ``record``, as ``kind``'s rows."""
    ids = f"""
        SELECT l.room_id, x.named
        FROM ({source}) l(room_id, j)
        -- OFFSET 0 keeps each one-row subquery from being inlined, which
        -- would cast the whole event again at every use of its result.
        CROSS JOIN LATERAL (SELECT {_jsonb('l.j')} -> 'content' OFFSET 0) b(c)
        CROSS JOIN LATERAL ({record.ids_sql(kind)}) i(id)
        CROSS JOIN LATERAL (
            SELECT CASE WHEN jsonb_typeof(i.id) = 'string' THEN i.id #>> '{{}}' END
            OFFSET 0
        ) x(named)
        WHERE {_LISTABLE_SQL}
    """
    txn.execute(
        f"""
        INSERT INTO {record.table} (room_id, kind, {record.column})
        SELECT u.room_id, ?, u.named FROM ({ids}) u
        ON CONFLICT DO NOTHING
        """,
        (kind, *args),
    )


_CURRENT_LISTS_SQL = """
    SELECT cse.room_id, ej.json
    FROM current_state_events cse
    INNER JOIN event_json ej ON ej.event_id = cse.event_id
    WHERE cse.type = ? AND cse.state_key = ''
"""


# One row: the stream position the record is current up to.
_CREATE_POSITION_SQL = """
    CREATE TABLE IF NOT EXISTS pangea_activity_session_room_position (
        lock CHAR(1) NOT NULL DEFAULT 'X' UNIQUE CHECK (lock = 'X'),
        position BIGINT NOT NULL
    )
"""
# Serialises the catch-up across Synapse's processes; distinct from the
# module's other advisory keys (schema_lock.py).
_CATCH_UP_LOCK_KEY = 741882941
# ``_resume_txn``'s answer for a record already caught up.
_CURRENT = object()

_PLANS_SQL = f"""
    SELECT cse.room_id, {_ACTIVITY_ID_SQL}
    FROM current_state_events cse
    INNER JOIN event_json ej ON ej.event_id = cse.event_id
    WHERE cse.type = ? AND cse.state_key = ''
"""


def _last_issued_txn(txn: Any) -> int:
    """The highest stream id Synapse's event sequence has handed out; every
    position a reader writes is at or below it."""
    txn.execute("SELECT last_value FROM events_stream_seq")
    row = txn.fetchone()
    return int(row[0])


class ActivityUsageStore:
    def __init__(self, api: ModuleApi) -> None:
        self._main = api._hs.get_datastores().main
        self._db = self._main.db_pool
        self._ready = False

    def _in(self, column: str, values: Sequence[str]) -> Tuple[str, List[Any]]:
        clause, args = make_in_list_sql_clause(self._db.engine, column, values)
        return clause, list(args)

    def written_up_to(self) -> int:
        return self._main.get_room_max_stream_ordering()

    async def state_lost_before(self, cursor: int) -> bool:
        return await state_lost_before(self._db, cursor)

    async def _ensure(self) -> None:
        if self._ready:
            return

        def create(txn: Any) -> None:
            lock_schema(txn)
            txn.execute("SELECT to_regclass('pangea_activity_session_room_kept')")
            row = txn.fetchone()
            kept_is_new = row is None or row[0] is None
            txn.execute(_CREATE_SESSION_ROOMS_SQL)
            txn.execute(_CREATE_SESSION_ROOMS_INDEX_SQL)
            txn.execute(_CREATE_POSITION_SQL)
            txn.execute(_CREATE_KEPT_SQL)
            txn.execute(_CREATE_KEPT_INDEX_SQL)
            txn.execute(_CREATE_COURSE_LISTS_SQL)
            txn.execute(_CREATE_COURSE_LISTS_INDEX_SQL)
            txn.execute(_CREATE_COURSE_LIST_POSITION_SQL)
            txn.execute(_CREATE_CAN_DO_LISTS_SQL)
            txn.execute(_CREATE_CAN_DO_LISTS_INDEX_SQL)
            txn.execute(_CREATE_CAN_DO_LIST_POSITION_SQL)
            if kept_is_new:
                # A record built before rooms were kept never copied the
                # rooms left before it: the next catch-up builds it whole.
                txn.execute("DELETE FROM pangea_activity_session_room_position")

        await self._db.runInteraction("activity_usage_create", create)
        self._ready = True

    async def catch_up(self, lists: Optional[ListRecord] = None) -> None:
        """Bring the session room record, and the course list record named by
        ``lists``, up to everything Synapse has written. Every read calls this
        first, so a session started or a list edited a moment ago counts. Only
        the delete checks ask for lists, so a list event no read can parse
        fails those (closed) without holding back the totals reads."""
        await self._ensure()
        upto = self.written_up_to()
        # READ COMMITTED, so each statement after the lock sees what the
        # reader that held it before committed. At Synapse's default
        # REPEATABLE READ the snapshot is taken at the lock statement, before
        # that commit, and two first builds collide on the primary key.
        await self._db.runInteraction(
            "activity_usage_catch_up",
            self._catch_up_txn,
            upto,
            lists,
            isolation_level=IsolationLevel.READ_COMMITTED,
        )

    def _catch_up_txn(self, txn: Any, upto: int, lists: Optional[ListRecord]) -> None:
        txn.execute("SELECT pg_advisory_xact_lock(?)", (_CATCH_UP_LOCK_KEY,))
        since = self._resume_txn(txn, SESSION_POSITION, upto, "session room")
        if since is not _CURRENT:
            self._sessions_txn(txn, since, upto)
            self._set_position_txn(txn, SESSION_POSITION, upto)
        if lists is None:
            return
        since = self._resume_txn(txn, lists.position, upto, lists.label)
        if since is not _CURRENT:
            self._course_lists_txn(txn, lists, since, upto)
            self._set_position_txn(txn, lists.position, upto)

    def _resume_txn(self, txn: Any, table: str, upto: int, record: str) -> Any:
        """Where one record resumes: ``_CURRENT`` when it is caught up, the
        position to follow changes from, or None to build it whole."""
        txn.execute(f"SELECT position FROM {table}")
        row = txn.fetchone()
        if row is None:
            return None
        position = int(row[0])
        # A position past every stream id Synapse has handed out cannot come
        # from a reader: the module's tables were restored or edited apart
        # from Synapse's. The record may be missing rooms, and a missing room
        # would let the delete check pass, so it is rebuilt.
        if position > _last_issued_txn(txn):
            logger.error(
                "activity_usage: the %s record's position %s is past every "
                "event Synapse has written; rebuilding it",
                record,
                position,
            )
            return None
        # Otherwise a record at or past ``upto`` was caught up by another
        # reader that read a later position first; it is current.
        if position >= upto:
            return _CURRENT
        if state_lost_before_txn(txn, position):
            logger.warning(
                "activity_usage: the state-change record no longer reaches "
                "position %s; rebuilding the %s record",
                position,
                record,
            )
            return None
        return position

    def _set_position_txn(self, txn: Any, table: str, upto: int) -> None:
        txn.execute(f"DELETE FROM {table}")
        txn.execute(f"INSERT INTO {table} (position) VALUES (?)", (upto,))

    def _sessions_txn(self, txn: Any, since: Optional[int], upto: int) -> None:
        if since is None:
            # Whole: every room's current plan. Later changes replay
            # harmlessly, since each one rereads the room's current plan.
            txn.execute("DELETE FROM pangea_activity_session_room")
            txn.execute(
                "INSERT INTO pangea_activity_session_room (room_id, activity_id) "
                f"SELECT * FROM ({_PLANS_SQL}) p(room_id, activity_id) "
                "WHERE activity_id IS NOT NULL AND activity_id <> ''",
                (PLAN_TYPE,),
            )
            # Rooms left before now, as far back as the change record goes.
            self._keep_txn(txn, self._changes_txn(txn, PLAN_TYPE, None, upto)[1])
            txn.execute(
                "DELETE FROM pangea_activity_session_room_kept k WHERE EXISTS ("
                "SELECT 1 FROM pangea_activity_session_room r "
                "WHERE r.room_id = k.room_id)"
            )
        else:
            rooms, left = self._changes_txn(txn, PLAN_TYPE, since, upto)
            if rooms:
                clause, args = self._in("room_id", rooms)
                txn.execute(
                    f"DELETE FROM pangea_activity_session_room WHERE {clause}",
                    args,
                )
                clause, args = self._in("cse.room_id", rooms)
                txn.execute(
                    "INSERT INTO pangea_activity_session_room (room_id, activity_id) "
                    f"SELECT * FROM ({_PLANS_SQL} AND {clause}) p(room_id, activity_id) "
                    "WHERE activity_id IS NOT NULL AND activity_id <> ''",
                    (PLAN_TYPE, *args),
                )
                self._keep_txn(txn, left)
                # A kept room whose plan is back is counted live again.
                clause, args = self._in("k.room_id", rooms)
                txn.execute(
                    f"DELETE FROM pangea_activity_session_room_kept k WHERE {clause} "
                    "AND EXISTS (SELECT 1 FROM pangea_activity_session_room r "
                    "WHERE r.room_id = k.room_id)",
                    args,
                )
        # A purged room's copy is deleted, not only hidden by the reads' join:
        # it holds the learners' ids and summaries. A purge writes no event,
        # so this runs at the next catch-up that follows any new one.
        txn.execute(
            "DELETE FROM pangea_activity_session_room_kept k "
            "WHERE NOT EXISTS (SELECT 1 FROM rooms WHERE rooms.room_id = k.room_id)"
        )

    def _changes_txn(
        self, txn: Any, kind: str, since: Optional[int], upto: int
    ) -> Tuple[List[str], Dict[str, int]]:
        """The rooms whose ``kind`` state changed in the range; and, of those,
        each one whose latest change there dropped it with no new event (the
        server left the room, or a state reset), with that change's stream
        position."""
        txn.execute(
            """
            SELECT room_id, stream_id, event_id IS NULL
            FROM current_state_delta_stream
            WHERE stream_id > ? AND stream_id <= ? AND type = ? AND state_key = ''
            ORDER BY stream_id
            """,
            (-1 if since is None else since, upto, kind),
        )
        latest: Dict[str, Tuple[int, bool]] = {}
        for room, stream, dropped in txn.fetchall():
            latest[room] = (int(stream), bool(dropped))
        left = {room: stream for room, (stream, dropped) in latest.items() if dropped}
        return list(latest), left

    def _keep_txn(self, txn: Any, left: Mapping[str, int]) -> None:
        """Copy each left room's last plan, seats and summaries, read from the
        events its drop replaced, into the kept table. A room whose events
        are gone (purged) is skipped."""
        rooms = list(left)
        for start in range(0, len(rooms), _KEEP_BATCH):
            batch = rooms[start : start + _KEEP_BATCH]
            clause, args = self._in("d.room_id", batch)
            txn.execute(
                f"""
                SELECT d.room_id, d.stream_id, d.type, d.state_key, ej.json
                FROM current_state_delta_stream d
                INNER JOIN event_json ej ON ej.event_id = d.prev_event_id
                WHERE d.event_id IS NULL AND d.type IN (?, ?, ?, ?) AND {clause}
                """,
                (CREATE_TYPE, PLAN_TYPE, ROLES_TYPE, SUMMARY_TYPE, *args),
            )
            sessions: Dict[str, Session] = {}
            rest: List[Tuple[str, str, str, Dict[str, Any]]] = []
            server_left: Set[str] = set()
            for room, stream, kind, state_key, raw in txn.fetchall():
                if int(stream) != left[room]:
                    continue
                if kind == CREATE_TYPE:
                    server_left.add(room)
                    continue
                event = _event(raw)
                content = event.get("content")
                if kind == PLAN_TYPE and state_key == "":
                    if isinstance(content, Mapping):
                        sessions[room] = Session(plan=content, room=room)
                else:
                    rest.append((room, kind, state_key, event))
            for room, kind, state_key, event in rest:
                if room in sessions:
                    _add_state(sessions[room], kind, state_key, event)
            # Leaving a room drops every key, the create event's too. A plan
            # dropped while the server stays in the room is a state reset:
            # the room is not kept, as before rooms were kept.
            reset = [room for room in sessions if room not in server_left]
            if reset:
                logger.warning(
                    "activity_usage: %d session plan(s) dropped by a state reset; "
                    "those rooms are no longer counted",
                    len(reset),
                )
            sessions = {r: v for r, v in sessions.items() if r in server_left}
            self._join_txn(txn, sessions)
            rows = []
            for room, session in sessions.items():
                activity = session.plan.get("activity_id")
                if isinstance(activity, str) and activity:
                    rows.append((room, activity, _session_json(session)))
            if rows:
                txn.execute_values(
                    """
                    INSERT INTO pangea_activity_session_room_kept
                        (room_id, activity_id, session)
                    VALUES ?
                    ON CONFLICT (room_id) DO UPDATE
                    SET activity_id = EXCLUDED.activity_id, session = EXCLUDED.session
                    """,
                    rows,
                    fetch=False,
                )

    def _course_lists_txn(
        self, txn: Any, record: ListRecord, since: Optional[int], upto: int
    ) -> None:
        """Bring ``record``'s rows up to ``upto``: whole when ``since`` is
        None, else only for the spaces whose list or pins changed after it."""
        for kind in LIST_TYPES:
            if since is None:
                # Every space holding this state now is read again. A space
                # that no longer holds it keeps its rows: they are its last
                # version's, and a missing row would let a delete through.
                txn.execute(
                    f"DELETE FROM {record.table} c "
                    "WHERE c.kind = ? AND EXISTS (SELECT 1 FROM current_state_events "
                    "cse WHERE cse.room_id = c.room_id AND cse.type = ? "
                    "AND cse.state_key = '')",
                    (kind, kind),
                )
            # Current state may already be past ``upto``, so each space the
            # record shows changing is set from its version as of ``upto``.
            read = self._list_versions_txn(txn, record, kind, since, upto)
            if since is None:
                # The rest are read from current state once: their last change
                # is older than the record (so current state is that version),
                # or its event could not be read.
                source, args = _CURRENT_LISTS_SQL, [kind]
                if read:
                    clause, more = self._in("cse.room_id", sorted(read))
                    source += f" AND NOT ({clause})"
                    args += list(more)
                _insert_list_ids_txn(txn, record, kind, source, args)
        if since is None:
            # The reads join ``rooms``, so a purged space's rows already count
            # for nothing; they hold only CMS ids. Sweeping the whole
            # table at every catch-up would cost each list edit a scan of
            # every course's rows, so they are cleared only on a whole build.
            txn.execute(
                f"DELETE FROM {record.table} c "
                "WHERE NOT EXISTS (SELECT 1 FROM rooms WHERE rooms.room_id = c.room_id)"
            )

    def _list_versions_txn(
        self,
        txn: Any,
        record: ListRecord,
        kind: str,
        since: Optional[int],
        upto: int,
    ) -> Set[str]:
        """Set each space whose ``kind`` state changed in the range to the
        ids of its version as of ``upto``: the event its latest change there
        wrote or, for a drop (the server left, or a state reset), the one the
        drop replaced, so a dropped list keeps counting. A purged space is
        skipped: Synapse's purge deletes its events and its ``rooms`` row but
        keeps its state changes, and the reads count it for nothing. When the
        event of a space that still exists cannot be read, the space keeps the
        rows it had and the gap is reported. Returns the spaces whose version
        was read."""
        txn.execute(
            """
            SELECT d.room_id, d.stream_id, ej.event_id
            FROM current_state_delta_stream d
            INNER JOIN rooms ON rooms.room_id = d.room_id
            LEFT JOIN event_json ej
                ON ej.event_id = COALESCE(d.event_id, d.prev_event_id)
            WHERE d.stream_id > ? AND d.stream_id <= ? AND d.type = ?
            AND d.state_key = ''
            ORDER BY d.stream_id
            """,
            (-1 if since is None else since, upto, kind),
        )
        latest: Dict[str, Optional[str]] = {}
        for room, _stream, event_id in txn.fetchall():
            latest[room] = event_id
        found = [(room, e) for room, e in latest.items() if e is not None]
        missing = len(latest) - len(found)
        for start in range(0, len(found), _KEEP_BATCH):
            batch = found[start : start + _KEEP_BATCH]
            clause, args = self._in("room_id", [room for room, _ in batch])
            txn.execute(
                f"DELETE FROM {record.table} WHERE kind = ? AND {clause}",
                (kind, *args),
            )
            clause, args = self._in("ej.event_id", [e for _, e in batch])
            _insert_list_ids_txn(
                txn,
                record,
                kind,
                f"SELECT ej.room_id, ej.json FROM event_json ej WHERE {clause}",
                args,
            )
        if missing:
            logger.error(
                "activity_usage: %d %s event(s) could not be read; those "
                "spaces keep their last %s record",
                missing,
                kind,
                record.label,
            )
        return {room for room, _ in found}

    def _join_txn(self, txn: Any, sessions: Dict[str, Session]) -> None:
        if not sessions:
            return
        clause, args = self._in("room_id", list(sessions))
        txn.execute(
            f"""
            SELECT DISTINCT room_id, user_id FROM room_memberships
            WHERE membership = 'join' AND {clause}
            """,
            args,
        )
        _set_joined(sessions, txn.fetchall())

    async def in_use(self, activity_id: str) -> Tuple[int, int]:
        """The session rooms naming the activity now, finished or not; and
        the course spaces whose Can-Do list or pins name it, shown or
        removed."""
        await self.catch_up(ACTIVITY_LISTS)
        rows = await self._db.execute(
            "activity_usage_in_use",
            f"""
            SELECT
                (SELECT COUNT(*) FROM (
                    SELECT room_id FROM pangea_activity_session_room
                    WHERE activity_id = ?
                    UNION
                    SELECT k.room_id FROM {_KEPT_SQL} WHERE k.activity_id = ?
                ) u),
                (SELECT COUNT(DISTINCT c.room_id) FROM pangea_activity_course_list c
                 INNER JOIN rooms ON rooms.room_id = c.room_id
                 WHERE c.activity_id = ?)
            """,
            activity_id,
            activity_id,
            activity_id,
        )
        return int(rows[0][0]), int(rows[0][1])

    async def can_do_in_use(self, can_do_id: str) -> int:
        """The course spaces whose Can-Do list or pins name the Can-Do now,
        shown or removed."""
        await self.catch_up(CAN_DO_LISTS)
        rows = await self._db.execute(
            "activity_usage_can_do_in_use",
            """
            SELECT COUNT(DISTINCT c.room_id) FROM pangea_can_do_course_list c
            INNER JOIN rooms ON rooms.room_id = c.room_id
            WHERE c.can_do_id = ?
            """,
            can_do_id,
        )
        return int(rows[0][0])

    async def changes(
        self, since: int, upto: int, limit: int
    ) -> Tuple[ChangePage, List[str]]:
        """A page of changes to session plans, seats and summaries, with the
        activity ids of the plans those changes replaced: a room moved to
        another activity leaves the old one's totals too."""
        kinds = (PLAN_TYPE, ROLES_TYPE, SUMMARY_TYPE)
        rows = await self._db.execute(
            "activity_usage_changes",
            """
            SELECT stream_id, room_id, type, prev_event_id
            FROM current_state_delta_stream
            WHERE stream_id > ? AND stream_id <= ? AND type IN (?, ?, ?)
            ORDER BY stream_id
            LIMIT ?
            """,
            since,
            upto,
            *kinds,
            limit + 1,
        )
        page = page_changes(
            [(int(s), r, t == PLAN_TYPE) for s, r, t, _ in rows], limit, upto
        )
        if page.read_whole is not None:
            rows = await self._db.execute(
                "activity_usage_changes_at",
                """
                SELECT stream_id, room_id, type, prev_event_id
                FROM current_state_delta_stream
                WHERE stream_id = ? AND type IN (?, ?, ?)
                """,
                page.read_whole,
                *kinds,
            )
            page = _page(
                [(page.read_whole, r, t == PLAN_TYPE) for _, r, t, _ in rows],
                page.cursor,
                False,
                page.read_whole,
            )
        kept = set(page.room_ids)
        replaced = [
            prev
            for s, r, t, prev in rows
            if t == PLAN_TYPE
            and prev
            and r in kept
            and (page.read_whole is not None or int(s) <= page.cursor)
        ]
        return page, await self._plan_activities(replaced)

    async def _plan_activities(self, event_ids: Sequence[str]) -> List[str]:
        if not event_ids:
            return []
        clause, args = self._in("ej.event_id", event_ids)
        rows = await self._db.execute(
            "activity_usage_replaced_plans",
            f"SELECT DISTINCT {_ACTIVITY_ID_SQL} FROM event_json ej WHERE {clause}",
            *args,
        )
        return listable([a for (a,) in rows])

    async def room_activities(self, room_ids: Sequence[str]) -> List[str]:
        """The activity each room's current plan names, for the rooms that are
        sessions. The caller has caught the record up."""
        if not room_ids:
            return []
        clause, args = self._in("room_id", room_ids)
        kept_clause, kept_args = self._in("k.room_id", room_ids)
        rows = await self._db.execute(
            "activity_usage_room_activities",
            f"""
            SELECT activity_id FROM pangea_activity_session_room WHERE {clause}
            UNION
            SELECT k.activity_id FROM {_KEPT_SQL} WHERE {kept_clause}
            """,
            *args,
            *kept_args,
        )
        return listable([a for (a,) in rows])

    async def activity_ids(self, after: str, limit: int) -> List[str]:
        """Up to ``limit`` activity ids that sessions name, after ``after``.
        Only ids ``listable`` keeps are read, so the page token, the last id
        read, is always one the caller may see."""
        await self.catch_up()
        rows = await self._db.execute(
            "activity_usage_activity_ids",
            f"""
            SELECT activity_id FROM (
                SELECT activity_id FROM pangea_activity_session_room
                WHERE activity_id > ?
                UNION
                SELECT k.activity_id FROM {_KEPT_SQL} WHERE k.activity_id > ?
            ) u
            WHERE activity_id ~ ?
            ORDER BY activity_id
            LIMIT ?
            """,
            after,
            after,
            _LISTABLE_ID_SQL,
            limit,
        )
        return [a for (a,) in rows]

    async def totals(self, activity_ids: Sequence[str]) -> List[Dict[str, Any]]:
        """Whole totals of each activity, in the order given; an activity no
        session names any more comes back with zeros, so the caller replaces
        what it held. The caller has caught the record up."""
        if not activity_ids:
            return []
        clause, args = self._in("r.activity_id", activity_ids)
        plans = await self._db.execute(
            "activity_usage_session_plans",
            f"""
            SELECT r.room_id, r.activity_id, ej.json
            FROM pangea_activity_session_room r
            INNER JOIN current_state_events cse
                ON cse.room_id = r.room_id AND cse.type = ? AND cse.state_key = ''
            INNER JOIN event_json ej ON ej.event_id = cse.event_id
            WHERE {clause}
            """,
            PLAN_TYPE,
            *args,
        )
        sessions: Dict[str, Session] = {}
        by_activity: Dict[str, List[Session]] = {a: [] for a in activity_ids}
        # The activity id as the record holds it, so a room counts here
        # exactly when the live read and the id paging count it.
        for room, activity, raw in plans:
            content = _event(raw).get("content")
            if not isinstance(content, Mapping) or activity not in by_activity:
                continue
            session = Session(plan=content, room=room)
            sessions[room] = session
            by_activity[activity].append(session)
        await self._fill(sessions)
        clause, args = self._in("k.activity_id", activity_ids)
        kept = await self._db.execute(
            "activity_usage_kept_sessions",
            f"SELECT k.room_id, k.activity_id, k.session FROM {_KEPT_SQL} "
            f"WHERE {clause}",
            *args,
        )
        for room, activity, raw in kept:
            if room in sessions or activity not in by_activity:
                continue
            copy = _session_from_json(room, raw)
            if copy is not None:
                by_activity[activity].append(copy)
        return [activity_totals(a, by_activity[a]) for a in activity_ids]

    async def _fill(self, sessions: Dict[str, Session]) -> None:
        if not sessions:
            return
        clause, args = self._in("cse.room_id", list(sessions))
        rows = await self._db.execute(
            "activity_usage_session_state",
            f"""
            SELECT cse.room_id, cse.type, cse.state_key, ej.json
            FROM current_state_events cse
            INNER JOIN event_json ej ON ej.event_id = cse.event_id
            WHERE cse.type IN (?, ?) AND {clause}
            """,
            ROLES_TYPE,
            SUMMARY_TYPE,
            *args,
        )
        for room, kind, state_key, raw in rows:
            _add_state(sessions[room], kind, state_key, _event(raw))
        clause, args = self._in("room_id", list(sessions))
        joins = await self._db.execute(
            "activity_usage_joined",
            f"""
            SELECT DISTINCT room_id, user_id FROM room_memberships
            WHERE membership = 'join' AND {clause}
            """,
            *args,
        )
        _set_joined(sessions, joins)


def _add_state(
    session: Session, kind: str, state_key: str, event: Dict[str, Any]
) -> None:
    if kind == SUMMARY_TYPE:
        session.summaries[state_key] = event
    elif (
        kind == ROLES_TYPE
        and state_key == ""
        and isinstance(event.get("content"), Mapping)
    ):
        session.roles = event["content"]
        session.roles_ts = _int(event.get("origin_server_ts"))


def _set_joined(sessions: Dict[str, Session], joins: Iterable[Tuple[str, str]]) -> None:
    joined: Dict[str, Set[str]] = {}
    for room, user in joins:
        joined.setdefault(room, set()).add(user)
    for room, session in sessions.items():
        session.joined = frozenset(joined.get(room, ()))


def _session_json(session: Session) -> str:
    """What the totals read of a session, for the kept table: each summary
    only as far as ``learner_card`` reads it."""
    return json.dumps(
        {
            "plan": dict(session.plan),
            "roles": dict(session.roles) if session.roles is not None else None,
            "roles_ts": session.roles_ts,
            "summaries": {
                key: {
                    "sender": event.get("sender"),
                    "content": event.get("content"),
                    "origin_server_ts": event.get("origin_server_ts"),
                }
                for key, event in session.summaries.items()
            },
            "joined": sorted(session.joined),
        }
    )


def _session_from_json(room: str, raw: Any) -> Optional[Session]:
    loaded = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    if not isinstance(loaded, Mapping) or not isinstance(loaded.get("plan"), Mapping):
        # The module wrote every row itself, so this is a bug, not data.
        logger.error("activity_usage: a kept session room's copy cannot be read")
        return None
    roles = loaded.get("roles")
    summaries = loaded.get("summaries")
    joined = loaded.get("joined")
    return Session(
        plan=loaded["plan"],
        roles=roles if isinstance(roles, Mapping) else None,
        roles_ts=_int(loaded.get("roles_ts")),
        summaries=dict(summaries) if isinstance(summaries, Mapping) else {},
        joined=frozenset(joined) if isinstance(joined, list) else frozenset(),
        room=room,
    )


# What a CMS activity id can look like: the choreographer mints UUIDs, and
# older ids are slugs. A room's plan is written by its members, so anything
# else is left out rather than returned: it could carry a Matrix id or text.
_LISTABLE_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_LISTABLE_ID_SQL = "^[A-Za-z0-9_.-]{1,128}$"


def listable(activity_ids: Iterable[Optional[str]]) -> List[str]:
    ids = [a for a in activity_ids if a]
    kept = [a for a in ids if _LISTABLE_ID.fullmatch(a)]
    if len(kept) < len(ids):
        # Never the ids themselves: they may hold what must not be logged.
        logger.error(
            "activity_usage: left out %d activity id(s) that are not CMS ids",
            len(ids) - len(kept),
        )
    return kept


def _event(raw: Any) -> Dict[str, Any]:
    loaded = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    return loaded if isinstance(loaded, dict) else {}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


class _BadRequest(Exception):
    pass


class _WrongServer(Exception):
    pass


def _arg(request: SynapseRequest, name: str) -> Optional[str]:
    args: Dict[bytes, list] = dict(request.args or {})
    values = args.get(name.encode())
    if not values:
        return None
    return values[0].decode("utf-8", "replace")


def _cms_id(request: SynapseRequest, name: str) -> str:
    """The id a delete check asks about. The course list records keep only
    ids shaped like CMS ids, so any other would read as unused there: refused
    rather than counted 0."""
    value = _arg(request, name)
    if not value:
        raise _BadRequest(f"{name} is required")
    if not _LISTABLE_ID.fullmatch(value):
        raise _BadRequest(f"{name} is not a CMS id")
    return value


def after_token(activity_id: str) -> str:
    """The page token: the last id read, encoded so the caller treats it as
    opaque."""
    return base64.urlsafe_b64encode(activity_id.encode("utf-8")).decode("ascii")


def from_after_token(token: Optional[str]) -> str:
    if token is None:
        return ""
    try:
        return base64.b64decode(
            token.encode("ascii"), altchars=b"-_", validate=True
        ).decode("utf-8")
    except (binascii.Error, UnicodeError, ValueError) as e:
        raise _BadRequest("after must be a next_after this endpoint returned") from e


def _limit(request: SynapseRequest) -> int:
    raw = _arg(request, "limit")
    if raw is None:
        return DEFAULT_LIMIT
    if not (raw.isascii() and raw.isdigit()) or not 1 <= int(raw) <= MAX_LIMIT:
        raise _BadRequest(f"limit must be an integer from 1 to {MAX_LIMIT}")
    return int(raw)


class ActivityUsageResource(Resource):
    isLeaf = True

    def __init__(self, api: ModuleApi, store: ActivityUsageStore, mode: str) -> None:
        super().__init__()
        self._api = api
        self._auth = api._hs.get_auth()
        self._store = store
        self._mode = mode

    def render_GET(self, request: SynapseRequest):
        run_in_background(self._handle, request)
        return server.NOT_DONE_YET

    async def _handle(self, request: SynapseRequest) -> None:
        try:
            requester = await self._auth.get_user_by_req(request)
        # silent-ok: the caller's auth failure, answered 401 (logged at INFO)
        except (
            MissingClientTokenError,
            InvalidClientTokenError,
            InvalidClientCredentialsError,
            AuthError,
        ) as e:
            # Synapse's own answer: 401 for a missing or unknown token, its
            # own code (a locked or suspended account) otherwise.
            logger.info("activity_usage: authentication failed: %s", e)
            respond_with_json(
                request,
                e.code,
                {"error": e.msg, "errcode": e.errcode},
                send_cors=True,
            )
            return
        try:
            if not await self._api.is_user_admin(requester.user.to_string()):
                respond_with_json(
                    request,
                    403,
                    {
                        "error": "Forbidden: server admin required",
                        "errcode": "M_FORBIDDEN",
                    },
                    send_cors=True,
                )
                return
            body = await getattr(self, "_" + self._mode)(request)
            respond_with_json(request, 200, body, send_cors=True)
        # silent-ok: the caller's malformed request, answered 400 with the reason
        except _BadRequest as e:
            respond_with_json(request, 400, {"error": str(e)}, send_cors=True)
        # silent-ok: a cursor from another server, refused 409 with the reason
        except _WrongServer as e:
            logger.warning("activity_usage: %s", e)
            respond_with_json(
                request,
                409,
                {"error": str(e), "errcode": "ORG.PANGEA.WRONG_SERVER"},
                send_cors=True,
            )
        except Exception:
            # The delete check reads a failure as in use (CMS activity-usage
            # doc), so this must never answer with a count.
            logger.exception("activity_usage: %s read failed", self._mode)
            respond_with_json(
                request, 500, {"error": "Internal server error"}, send_cors=True
            )

    async def _in_use(self, request: SynapseRequest) -> Dict[str, Any]:
        activity_id = _cms_id(request, "activity_id")
        session_rooms, course_lists = await self._store.in_use(activity_id)
        return {
            "activity_id": activity_id,
            "session_rooms": session_rooms,
            "course_lists": course_lists,
        }

    async def _can_do_in_use(self, request: SynapseRequest) -> Dict[str, Any]:
        can_do_id = _cms_id(request, "can_do_id")
        return {
            "can_do_id": can_do_id,
            "course_lists": await self._store.can_do_in_use(can_do_id),
        }

    async def _changes(self, request: SynapseRequest) -> Dict[str, Any]:
        raw = _arg(request, "since")
        limit = _limit(request)
        written_up_to = self._store.written_up_to()
        here = self._api.server_name
        if raw is None:
            return {"resync": True, "cursor": format_cursor(here, written_up_to)}
        parsed = parse_cursor(raw)
        if parsed is None:
            raise _BadRequest("since must be a cursor this endpoint returned")
        server_name, since = parsed
        if server_name != here:
            raise _WrongServer(
                f"since is a cursor from {server_name}, not from this server ({here})"
            )
        lost = since <= written_up_to and await self._store.state_lost_before(since)
        if not cursor_is_current(since, written_up_to, lost):
            logger.warning(
                "activity_usage: cursor %s does not fit (written up to %s, "
                "changes lost: %s); the caller starts over",
                since,
                written_up_to,
                lost,
            )
            return {"resync": True, "cursor": format_cursor(here, written_up_to)}
        upto = min(written_up_to, since + CHANGE_WINDOW)
        await self._store.catch_up()
        page, replaced = await self._store.changes(since, upto, limit)
        current = await self._store.room_activities(page.room_ids)
        activities = sorted(set(current) | set(replaced))
        return {
            "resync": False,
            "activities": await self._store.totals(activities),
            "cursor": format_cursor(here, page.cursor),
            "caught_up": page.caught_up and upto == written_up_to,
        }

    async def _activities(self, request: SynapseRequest) -> Dict[str, Any]:
        limit = _limit(request)
        after = from_after_token(_arg(request, "after"))
        ids = await self._store.activity_ids(after, limit)
        return {
            "activities": await self._store.totals(listable(ids)),
            "next_after": after_token(ids[-1]) if len(ids) == limit else None,
        }


def register_activity_usage(api: ModuleApi) -> Optional[ActivityUsageStore]:
    store = ActivityUsageStore(api)
    if not isinstance(store._db.engine, PostgresEngine):
        logger.error(
            "activity_usage: needs PostgreSQL; its reads are not registered "
            "on this server"
        )
        return None
    for mode in ("in_use", "can_do_in_use", "changes", "activities"):
        api.register_web_resource(
            path=PATH + mode, resource=ActivityUsageResource(api, store, mode)
        )
    return store
