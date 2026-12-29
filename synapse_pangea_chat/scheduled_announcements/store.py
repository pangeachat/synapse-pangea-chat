"""One row for each announcement kept for a later time.

Every write but the two named below is a compare-and-set on ``version``, and
every change adds 1 to it, so of two people (or a person and the clock) acting
on one row, the second finds it changed and does nothing.

The two that skip the version: a sent row is deleted whatever happened to it
meanwhile, because the announcement is in the chat; and an account's deletion
strips its rows in whatever state they are.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional, Sequence

from synapse_pangea_chat.schema_lock import lock_schema

Row = Dict[str, Any]

WAITING = "waiting"
SENDING = "sending"
NOT_SENT = "not_sent"
CHECK = "check"

LATE = "late"
NOT_ADMIN = "not_admin"
CHAT_CHANGED = "chat_changed"
REFUSED = "refused"
WRITER_GONE = "writer_gone"

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS pangea_scheduled_announcement (
        id TEXT PRIMARY KEY,
        course_room_id TEXT NOT NULL,
        chat_room_id TEXT NOT NULL,
        writer TEXT,
        messages TEXT NOT NULL,
        send_at_ms BIGINT NOT NULL,
        state TEXT NOT NULL,
        reason TEXT,
        version BIGINT NOT NULL,
        created_at_ms BIGINT NOT NULL,
        claimed_at_ms BIGINT
    )
    """,
    # The rows a look reads: the due ones, and those left mid-send.
    "CREATE INDEX IF NOT EXISTS pangea_scheduled_announcement_due"
    " ON pangea_scheduled_announcement (state, send_at_ms)",
    "CREATE INDEX IF NOT EXISTS pangea_scheduled_announcement_course"
    " ON pangea_scheduled_announcement (course_room_id)",
)

_COLUMNS = (
    "id",
    "course_room_id",
    "chat_room_id",
    "writer",
    "messages",
    "send_at_ms",
    "state",
    "reason",
    "version",
    "created_at_ms",
    "claimed_at_ms",
)


def _row(raw: Sequence[Any]) -> Row:
    row = dict(zip(_COLUMNS, raw))
    row["messages"] = json.loads(row["messages"])
    return row


def announcement_view(row: Row) -> Row:
    """The row as the routes and the data export give it."""
    return {key: row[key] for key in _COLUMNS if key != "claimed_at_ms"}


class ScheduledAnnouncementStore:
    def __init__(self, homeserver: Any) -> None:
        self._db = homeserver.get_datastores().main.db_pool
        self._ready = False

    async def ensure(self) -> None:
        if self._ready:
            return

        def create(txn: Any) -> None:
            lock_schema(txn)
            for sql in SCHEMA:
                txn.execute(sql)

        await self._db.runInteraction("pangea_scheduled_announcement_schema", create)
        self._ready = True

    async def _run(self, name: str, func: Callable[[Any], Any]) -> Any:
        await self.ensure()
        return await self._db.runInteraction(
            f"pangea_scheduled_announcement_{name}", func
        )

    # --- reads ---

    async def get(self, ident: str) -> Optional[Row]:
        def select(txn: Any) -> Optional[Row]:
            txn.execute(
                "SELECT id, course_room_id, chat_room_id, writer, messages,"
                " send_at_ms, state, reason, version, created_at_ms, claimed_at_ms"
                " FROM pangea_scheduled_announcement WHERE id = ?",
                (ident,),
            )
            raw = txn.fetchone()
            return _row(raw) if raw is not None else None

        return await self._run("get", select)

    async def in_course(self, course_room_id: str) -> List[Row]:
        """The course's rows, soonest first."""

        def select(txn: Any) -> List[Row]:
            txn.execute(
                "SELECT id, course_room_id, chat_room_id, writer, messages,"
                " send_at_ms, state, reason, version, created_at_ms, claimed_at_ms"
                " FROM pangea_scheduled_announcement"
                " WHERE course_room_id = ? ORDER BY send_at_ms, created_at_ms, id",
                (course_room_id,),
            )
            return [_row(raw) for raw in txn.fetchall()]

        return await self._run("list", select)

    async def written_by(self, user_id: str) -> List[Row]:
        """One person's rows, in every course, for their data export."""

        def select(txn: Any) -> List[Row]:
            txn.execute(
                "SELECT id, course_room_id, chat_room_id, writer, messages,"
                " send_at_ms, state, reason, version, created_at_ms, claimed_at_ms"
                " FROM pangea_scheduled_announcement"
                " WHERE writer = ? ORDER BY send_at_ms, created_at_ms, id",
                (user_id,),
            )
            return [_row(raw) for raw in txn.fetchall()]

        return await self._run("written_by", select)

    async def waiting_in(self, course_room_id: str) -> int:
        """How many of the course's rows are waiting."""

        def select(txn: Any) -> int:
            txn.execute(
                "SELECT COUNT(*) FROM pangea_scheduled_announcement"
                " WHERE course_room_id = ? AND state = 'waiting'",
                (course_room_id,),
            )
            return int(txn.fetchone()[0])

        return await self._run("waiting", select)

    async def due(self, now_ms: int) -> List[str]:
        """The ids of the rows whose time has come, oldest first. Ids only: a
        look reads each row again when its turn comes."""

        def select(txn: Any) -> List[str]:
            txn.execute(
                "SELECT id FROM pangea_scheduled_announcement"
                " WHERE state = 'waiting' AND send_at_ms <= ?"
                " ORDER BY send_at_ms, created_at_ms, id",
                (now_ms,),
            )
            return [raw[0] for raw in txn.fetchall()]

        return await self._run("due", select)

    # --- writes ---

    async def add(self, row: Row) -> None:
        def write(txn: Any) -> None:
            txn.execute(
                "INSERT INTO pangea_scheduled_announcement (id, course_room_id,"
                " chat_room_id, writer, messages, send_at_ms, state, reason,"
                " version, created_at_ms, claimed_at_ms)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(_stored(row)[key] for key in _COLUMNS),
            )

        await self._run("add", write)

    async def change(self, row: Row, **changes: Any) -> Optional[Row]:
        """``row`` with ``changes`` and the next version, or None when it is no
        longer the row that was read."""
        after = {**row, **changes, "version": row["version"] + 1}
        stored = _stored(after)

        def write(txn: Any) -> bool:
            txn.execute(
                "UPDATE pangea_scheduled_announcement SET messages = ?,"
                " send_at_ms = ?, state = ?, reason = ?, claimed_at_ms = ?,"
                " version = ? WHERE id = ? AND version = ?",
                (
                    stored["messages"],
                    stored["send_at_ms"],
                    stored["state"],
                    stored["reason"],
                    stored["claimed_at_ms"],
                    stored["version"],
                    row["id"],
                    row["version"],
                ),
            )
            return bool(txn.rowcount == 1)

        return after if await self._run("change", write) else None

    async def delete(self, row: Row) -> bool:
        """Delete the row, unless it is no longer the row that was read."""

        def write(txn: Any) -> bool:
            txn.execute(
                "DELETE FROM pangea_scheduled_announcement"
                " WHERE id = ? AND version = ?",
                (row["id"], row["version"]),
            )
            return bool(txn.rowcount == 1)

        return await self._run("delete", write)

    async def delete_sent(self, ident: str) -> None:
        def write(txn: Any) -> None:
            txn.execute(
                "DELETE FROM pangea_scheduled_announcement WHERE id = ?", (ident,)
            )

        await self._run("sent", write)

    async def give_up_sending(self, before_ms: int) -> int:
        """Rows claimed before ``before_ms`` and still being sent were left by a
        server that stopped: whether they were posted is unknown, so a person
        has to look. Returns how many."""

        def write(txn: Any) -> int:
            txn.execute(
                "UPDATE pangea_scheduled_announcement"
                " SET state = 'check', version = version + 1"
                " WHERE state = 'sending' AND claimed_at_ms < ?",
                (before_ms,),
            )
            return int(txn.rowcount)

        return await self._run("give_up", write)

    async def strip_writer(self, user_id: str) -> int:
        """Remove a deleted account's words, files and name from its rows.
        Returns how many rows it had."""

        def write(txn: Any) -> int:
            txn.execute(
                "UPDATE pangea_scheduled_announcement"
                " SET writer = NULL, messages = '[]', state = 'not_sent',"
                " reason = 'writer_gone', version = version + 1"
                " WHERE writer = ?",
                (user_id,),
            )
            return int(txn.rowcount)

        return await self._run("strip_writer", write)


def _stored(row: Row) -> Row:
    return {**row, "messages": json.dumps(row["messages"])}
