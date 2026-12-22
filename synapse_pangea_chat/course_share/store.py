"""The follower's stored position, the module's one table for course shares,
and the one lookup Synapse has no method for: the rooms holding a course's
record."""

from __future__ import annotations

from typing import Any, List, Optional

from synapse_pangea_chat.schema_lock import lock_schema

COURSE_SHARE = "pangea.course_share"

_CREATE_SQL = """
    CREATE TABLE IF NOT EXISTS pangea_course_share_position (
        name TEXT PRIMARY KEY,
        stream_id BIGINT NOT NULL
    )
"""
_NAME = "follower"
_START_SQL = """
    INSERT INTO pangea_course_share_position (name, stream_id) VALUES (?, ?)
    ON CONFLICT (name) DO NOTHING
"""
_LOAD_SQL = "SELECT stream_id FROM pangea_course_share_position WHERE name = ?"
_SAVE_SQL = "UPDATE pangea_course_share_position SET stream_id = ? WHERE name = ?"

# From the course's members, past and present, through the rooms they are in:
# Synapse indexes state by room, so asking for the record's type and key alone
# would read every room on the server.
_ROOMS_SQL = """
    SELECT DISTINCT record.room_id
    FROM local_current_membership AS known
    INNER JOIN local_current_membership AS own
        ON own.user_id = known.user_id AND own.membership = 'join'
    INNER JOIN current_state_events AS record
        ON record.room_id = own.room_id
        AND record.type = ? AND record.state_key = known.room_id
    WHERE known.room_id = ?
"""


class CourseShareStore:
    def __init__(self, homeserver: Any) -> None:
        self._db = homeserver.get_datastores().main.db_pool

    async def start(self, head: int) -> int:
        """The stored position; ``head`` on the very first start."""

        def txn(txn: Any) -> int:
            lock_schema(txn)
            txn.execute(_CREATE_SQL)
            txn.execute(_START_SQL, (_NAME, head))
            txn.execute(_LOAD_SQL, (_NAME,))
            return int(txn.fetchone()[0])

        return await self._db.runInteraction("pangea_course_share_start", txn)

    async def save(self, position: int) -> None:
        def txn(txn: Any) -> None:
            txn.execute(_SAVE_SQL, (position, _NAME))

        await self._db.runInteraction("pangea_course_share_save", txn)

    async def rooms(self, course: str, student: Optional[str] = None) -> List[str]:
        """The rooms holding ``course``'s record, active or ended; with
        ``student``, only those ``student`` is in."""
        sql, args = _ROOMS_SQL, [COURSE_SHARE, course]
        if student is not None:
            sql, args = sql + " AND known.user_id = ?", [*args, student]

        def txn(txn: Any) -> List[str]:
            txn.execute(sql, args)
            return sorted(room for (room,) in txn.fetchall())

        return await self._db.runInteraction("pangea_course_share_rooms", txn)
