"""One pending job per user, run at a set time: the store behind scheduled
account deletion and scheduled data export.

Each feature has its own table with the same columns, named after its label
(``<label>_schedule``). The names are the ones both tables already have on the
servers.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from synapse_pangea_chat.schema_lock import lock_schema


class UserScheduleStore:
    def __init__(self, db_pool: Any, clock: Any, label: str) -> None:
        """``label`` is a fixed name in our code, never input: it is written
        into the SQL as part of the table's name."""
        self._db_pool = db_pool
        self._clock = clock
        self._label = label
        self._table = f"{label}_schedule"
        self._table_ready = False

    async def ensure_table(self) -> None:
        if self._table_ready:
            return

        def _create_table(txn: Any) -> None:
            lock_schema(txn)
            txn.execute(f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    user_id TEXT PRIMARY KEY,
                    execute_at_ms BIGINT NOT NULL,
                    requested_at_ms BIGINT NOT NULL,
                    requested_by TEXT NOT NULL,
                    requested_by_admin BOOLEAN NOT NULL DEFAULT FALSE,
                    attempts INTEGER NOT NULL DEFAULT 0
                )
                """)
            # Migrate pre-existing installs that created the table without
            # the attempts column.
            txn.execute(f"""
                ALTER TABLE {self._table}
                ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0
                """)
            txn.execute(f"""
                CREATE INDEX IF NOT EXISTS {self._table}_execute_at_idx
                ON {self._table}(execute_at_ms)
                """)

        await self._db_pool.runInteraction(
            f"{self._label}_create_schedule_table", _create_table
        )
        self._table_ready = True

    async def upsert(
        self,
        user_id: str,
        execute_at_ms: int,
        requested_by: str,
        requested_by_admin: bool,
        attempts: int = 0,
    ) -> None:
        def _upsert(txn: Any) -> None:
            txn.execute(
                f"""
                INSERT INTO {self._table}
                    (user_id, execute_at_ms, requested_at_ms, requested_by,
                     requested_by_admin, attempts)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (user_id)
                DO UPDATE SET
                    execute_at_ms = EXCLUDED.execute_at_ms,
                    requested_at_ms = EXCLUDED.requested_at_ms,
                    requested_by = EXCLUDED.requested_by,
                    requested_by_admin = EXCLUDED.requested_by_admin,
                    attempts = EXCLUDED.attempts
                """,
                (
                    user_id,
                    execute_at_ms,
                    self._clock.time_msec(),
                    requested_by,
                    requested_by_admin,
                    attempts,
                ),
            )

        await self._db_pool.runInteraction(f"{self._label}_upsert_schedule", _upsert)

    async def delete(self, user_id: str) -> bool:
        """True when the user had a pending job."""

        def _delete(txn: Any) -> bool:
            txn.execute(f"DELETE FROM {self._table} WHERE user_id = ?", (user_id,))
            return bool(txn.rowcount)

        return await self._db_pool.runInteraction(
            f"{self._label}_delete_schedule", _delete
        )

    async def get(self, user_id: str) -> Optional[Dict[str, Any]]:
        def _get(txn: Any) -> Optional[Dict[str, Any]]:
            txn.execute(
                f"""
                SELECT user_id, execute_at_ms, requested_at_ms, requested_by, requested_by_admin
                FROM {self._table}
                WHERE user_id = ?
                """,
                (user_id,),
            )
            row = txn.fetchone()
            if row is None:
                return None
            return {
                "user_id": row[0],
                "execute_at_ms": row[1],
                "requested_at_ms": row[2],
                "requested_by": row[3],
                "requested_by_admin": row[4],
            }

        return await self._db_pool.runInteraction(f"{self._label}_get_schedule", _get)

    async def claim(self, user_id: str) -> Optional[Dict[str, Any]]:
        """Take one user's job out of the table, due or not, and return it, so
        no other process runs it. ``None`` when the user has none."""

        def _claim(txn: Any) -> Optional[Dict[str, Any]]:
            txn.execute(
                f"""
                DELETE FROM {self._table}
                WHERE user_id = ?
                RETURNING user_id, execute_at_ms, requested_at_ms, requested_by,
                    requested_by_admin, attempts
                """,
                (user_id,),
            )
            row = txn.fetchone()
            if row is None:
                return None
            return {
                "user_id": row[0],
                "execute_at_ms": row[1],
                "requested_at_ms": row[2],
                "requested_by": row[3],
                "requested_by_admin": bool(row[4]),
                "attempts": int(row[5] or 0),
            }

        return await self._db_pool.runInteraction(
            f"{self._label}_claim_schedule", _claim
        )

    async def put_back(self, schedule: Dict[str, Any]) -> None:
        """Return a job taken by ``claim`` unchanged. One scheduled since then
        is newer and is kept instead."""

        def _put_back(txn: Any) -> None:
            txn.execute(
                f"""
                INSERT INTO {self._table}
                    (user_id, execute_at_ms, requested_at_ms, requested_by,
                     requested_by_admin, attempts)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (user_id) DO NOTHING
                """,
                (
                    schedule["user_id"],
                    schedule["execute_at_ms"],
                    schedule["requested_at_ms"],
                    schedule["requested_by"],
                    schedule["requested_by_admin"],
                    schedule["attempts"],
                ),
            )

        await self._db_pool.runInteraction(
            f"{self._label}_put_back_schedule", _put_back
        )

    async def claim_due(self, now_ms: int) -> List[Dict[str, Any]]:
        """Take every job that is due out of the table and return them, so no
        other process runs the same one."""

        def _claim(txn: Any) -> List[Dict[str, Any]]:
            txn.execute(
                f"""
                DELETE FROM {self._table}
                WHERE execute_at_ms <= ?
                RETURNING user_id, requested_by, requested_by_admin, attempts
                """,
                (now_ms,),
            )
            return [
                {
                    "user_id": row[0],
                    "requested_by": row[1],
                    "requested_by_admin": bool(row[2]),
                    "attempts": int(row[3] or 0),
                }
                for row in txn.fetchall()
            ]

        return await self._db_pool.runInteraction(
            f"{self._label}_claim_due_schedules", _claim
        )
