"""Durable whole-notice scheduling. Claim before any external side effect.

One schedule per decision (``NoticeRequest.schedule_key``). When due, the notice is
revalidated and its eligibility conditions rechecked before the shared delivery
service runs. An admin may cancel until the worker claims it; cancelling is
idempotent, and a claimed or uncertain delivery is not reported as cancelled.
A claim left ``pending_reconciliation`` is closed only by ``reconcile.py``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
    cast,
)

from synapse.metrics.background_process_metrics import run_as_background_process
from synapse.storage.engines import PostgresEngine

from synapse_pangea_chat.moderation.compat import (
    background_process_args,
    looping_call_interval,
)
from synapse_pangea_chat.notice_delivery.delivery_log import DeliveryConflict
from synapse_pangea_chat.notice_delivery.push_rule import BOT_NOTICE_EVENT_TYPE
from synapse_pangea_chat.notice_delivery.request import NoticeRequest
from synapse_pangea_chat.push_rules_writer import writes_push_rules

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.notice_delivery.schedule"
)
TABLE = "pangea_notice_schedule"


class NoticeSchedule:
    def __init__(
        self,
        api: Any,
        execute: Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]],
        external_link_hosts: Optional[Iterable[str]] = None,
    ):
        self._api = api
        self._external_link_hosts = external_link_hosts

        self._db = api._hs.get_datastores().main.db_pool
        self._clock = api._hs.get_clock()
        self._execute = execute
        self._ready = False
        self._running = False

    def start(self) -> None:
        # A person's first notice installs their bot-notice push rule, so only the
        # process that can write it claims notices. Claimed by another worker, a
        # first notice failed after its Notification_Log row was reserved, and an
        # uncertain delivery is never retried.
        if not writes_push_rules(self._api):
            return
        self._clock.looping_call(
            cast(Any, run_as_background_process),
            cast(Any, looping_call_interval(5)),
            *background_process_args(
                self._api._hs, "pangea_notice_schedule", self.run_due
            ),
        )

    async def _ensure_table(self) -> None:
        if self._ready:
            return

        def create(txn):
            if isinstance(self._db.engine, PostgresEngine):
                # IF NOT EXISTS alone can race PostgreSQL's catalog creation
                # when several processes initialize a newly deployed module.
                txn.execute("SELECT pg_advisory_xact_lock(741882936)")
            txn.execute(
                f"""CREATE TABLE IF NOT EXISTS {TABLE} (
                schedule_id TEXT PRIMARY KEY,
                decision_key TEXT NOT NULL UNIQUE,
                fingerprint TEXT NOT NULL,
                scheduled_at_ms BIGINT NOT NULL,
                status TEXT NOT NULL,
                payload TEXT,
                result TEXT
            )"""
            )
            txn.execute(
                f"CREATE INDEX IF NOT EXISTS {TABLE}_due ON {TABLE}(status, scheduled_at_ms)"
            )

        await self._db.runInteraction("notice_schedule_schema", create)
        self._ready = True

    async def enqueue(self, body: Dict[str, Any]) -> Dict[str, Any]:
        req = NoticeRequest.parse(body, external_link_hosts=self._external_link_hosts)
        timestamp = datetime.fromisoformat(body["scheduled_at"].replace("Z", "+00:00"))

        due = int(timestamp.timestamp() * 1000)
        payload = json.dumps(
            body, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        if len(payload.encode()) > 768_000:
            raise ValueError("Scheduled request is too large")
        fingerprint = hashlib.sha256(payload.encode()).hexdigest()
        key = req.schedule_key()
        await self._ensure_table()

        def insert(txn):
            # ON CONFLICT plus the unique key serializes concurrent submissions.
            # Keep the fingerprint after deleting content so completed retries can
            # still distinguish the same decision from changed content.
            schedule_id = str(uuid.uuid4())
            txn.execute(
                f"INSERT INTO {TABLE} VALUES (?, ?, ?, ?, 'queued', ?, NULL) "
                f"ON CONFLICT (decision_key) DO UPDATE SET decision_key = excluded.decision_key "
                "RETURNING schedule_id, fingerprint, scheduled_at_ms, status, result",
                (schedule_id, key, fingerprint, due, payload),
            )
            row = txn.fetchone()
            if row[1] != fingerprint:
                raise DeliveryConflict(
                    "Run/person already has a different scheduled notice"
                )
            return self._response(row), row[0] != schedule_id

        result, duplicate = await self._db.runInteraction(
            "notice_schedule_enqueue", insert
        )
        return {**result, "duplicate": duplicate}

    @staticmethod
    def _response(row) -> Dict[str, Any]:
        return {
            "schedule_id": row[0],
            "scheduled_at_ms": row[2],
            "status": row[3],
            "result": json.loads(row[4]) if row[4] else None,
        }

    async def get(self, schedule_id: str) -> Dict[str, Any]:
        await self._ensure_table()

        def read(txn):
            txn.execute(
                f"SELECT schedule_id, fingerprint, scheduled_at_ms, status, result FROM {TABLE} WHERE schedule_id = ?",
                (schedule_id,),
            )
            row = txn.fetchone()
            if row is None:
                raise ValueError("Unknown schedule_id")
            return self._response(row)

        return await self._db.runInteraction("notice_schedule_read", read)

    async def run_due(self) -> None:
        # The timer starts background processes; it does not await the previous
        # tick. Slow CMS/SMTP responses must not grow concurrent drain loops.
        if self._running:
            return
        self._running = True
        try:
            await self._ensure_table()
            # Claim one at a time: a crash does not strand an unstarted batch.
            for _ in range(100):
                job = await self._db.runInteraction(
                    "notice_schedule_claim", self._claim
                )
                if job is None:
                    return
                schedule_id, payload = job
                try:
                    body = json.loads(payload)
                    body["_schedule_id"] = schedule_id
                    result = await self._execute(body)
                    status = "complete"
                    if result.get("log_status") == "pending_reconciliation" or (
                        result.get("reason") or ""
                    ).endswith("send_failed"):
                        status = "pending_reconciliation"
                    # Don't retain device tokens from the push transport.
                    push = result.get("push")
                    if push:
                        result["push"] = {
                            k: push[k] for k in ("attempted", "sent", "failed")
                        }
                    await self._finish(schedule_id, status, result)
                except Exception:
                    # The durable claim is already pending_reconciliation. Never
                    # requeue: event creation or transport may have succeeded.
                    logger.exception(
                        "Scheduled notice requires reconciliation: %s", schedule_id
                    )
        except Exception:
            logger.exception("Notice schedule polling failed")
        finally:
            self._running = False

    async def cancel(self, schedule_id: str) -> Dict[str, Any]:
        """Compete with _claim in SQL; never promise to retract a claimed send."""
        await self._ensure_table()

        def cancel(txn):
            txn.execute(
                f"UPDATE {TABLE} SET status = 'cancelled', payload = NULL "
                "WHERE schedule_id = ? AND status = 'queued'",
                (schedule_id,),
            )
            txn.execute(
                f"SELECT schedule_id, fingerprint, scheduled_at_ms, status, result FROM {TABLE} WHERE schedule_id = ?",
                (schedule_id,),
            )
            row = txn.fetchone()
            if row is None:
                raise ValueError("Unknown schedule_id")
            if row[3] != "cancelled":
                raise DeliveryConflict("Notice already claimed; cannot cancel delivery")
            return self._response(row)

        return await self._db.runInteraction("notice_schedule_cancel", cancel)

    def _claim(self, txn):
        txn.execute(
            f"SELECT schedule_id, payload FROM {TABLE} WHERE status = 'queued' AND scheduled_at_ms <= ? ORDER BY scheduled_at_ms LIMIT 1",
            (self._clock.time_msec(),),
        )
        row = txn.fetchone()
        if row is None:
            return None
        txn.execute(
            f"UPDATE {TABLE} SET status = 'pending_reconciliation' WHERE schedule_id = ? AND status = 'queued'",
            (row[0],),
        )
        return row if txn.rowcount == 1 else None

    async def unfinished(
        self, after: Optional[Tuple[int, str]] = None
    ) -> List[Tuple[str, str, int, Optional[Dict[str, Any]]]]:
        """Every schedule left ``pending_reconciliation``, oldest first, past
        ``after`` (a due time and schedule id): its id, decision key, due time
        and result. The payload stays unread; reconciling never needs it."""
        await self._ensure_table()
        due, schedule_id = after if after is not None else (-1, "")

        def read(txn):
            txn.execute(
                f"SELECT schedule_id, decision_key, scheduled_at_ms, result FROM {TABLE} "
                "WHERE status = 'pending_reconciliation' AND (scheduled_at_ms > ? "
                "OR (scheduled_at_ms = ? AND schedule_id > ?)) "
                "ORDER BY scheduled_at_ms, schedule_id",
                (due, due, schedule_id),
            )
            return txn.fetchall()

        rows = await self._db.runInteraction("notice_schedule_unfinished", read)
        return [
            (row[0], row[1], row[2], json.loads(row[3]) if row[3] else None)
            for row in rows
        ]

    async def notice_posted(self, schedule_id: str) -> Optional[bool]:
        """Whether this schedule's bot notice was posted. A scheduled notice the
        module records itself is posted, carrying its schedule id, before any
        email or push goes, so False proves nothing was sent. None when this
        cannot be told: the payload is gone, the room or its creation event
        is gone (a deleted or purged room keeps no notices to find), or a
        notice in the room was redacted, which may have pruned the schedule id
        from its content."""

        def read(txn):
            txn.execute(
                f"SELECT payload FROM {TABLE} WHERE schedule_id = ?", (schedule_id,)
            )
            row = txn.fetchone()
            try:
                room_id = json.loads(row[0])["notice_room_id"] if row else None
            except (TypeError, ValueError, KeyError):
                room_id = None
            if not isinstance(room_id, str) or not room_id:
                return None
            txn.execute(
                "SELECT 1 FROM rooms r JOIN events e ON e.room_id = r.room_id "
                "WHERE r.room_id = ? AND e.type = 'm.room.create'",
                (room_id,),
            )
            if txn.fetchone() is None:
                return None
            txn.execute(
                "SELECT j.json, r.redacts FROM events e "
                "JOIN event_json j ON j.event_id = e.event_id "
                "LEFT JOIN redactions r ON r.redacts = e.event_id "
                "WHERE e.room_id = ? AND e.type = ?",
                (room_id, BOT_NOTICE_EVENT_TYPE),
            )
            uncertain = False
            for raw, redacted in txn.fetchall():
                content = json.loads(raw).get("content") or {}
                if content.get("pangea.schedule_id") == schedule_id:
                    return True
                uncertain = uncertain or redacted is not None
            return None if uncertain else False

        return await self._db.runInteraction("notice_schedule_posted", read)

    async def settle(self, schedule_id: str, result: Dict[str, Any]) -> bool:
        """Close a schedule left ``pending_reconciliation`` with the result its
        record now holds. False when it was no longer waiting."""

        def close(txn):
            txn.execute(
                f"UPDATE {TABLE} SET status = 'complete', result = ?, payload = NULL "
                "WHERE schedule_id = ? AND status = 'pending_reconciliation'",
                (json.dumps(result), schedule_id),
            )
            return txn.rowcount == 1

        return await self._db.runInteraction("notice_schedule_settle", close)

    async def _finish(
        self, schedule_id: str, status: str, result: Dict[str, Any]
    ) -> None:
        def finish(txn):
            txn.execute(
                f"UPDATE {TABLE} SET status = ?, result = ?, payload = NULL WHERE schedule_id = ?",
                (status, json.dumps(result), schedule_id),
            )

        await self._db.runInteraction("notice_schedule_finish", finish)
