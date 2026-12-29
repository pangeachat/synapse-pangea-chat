"""Finish what a scheduled notice left unfinished, without ever sending (#441).

A notice this module schedules and records itself can stop short of its record in
two ways, and both leave its schedule ``pending_reconciliation``:

- Its outcome is known, but the CMS refused the row's last write (#414). The
  schedule kept the result, which is all that write needs, so it is written now.
- It was claimed and never finished (#336), so no result says whether it went.
  Only the operator settles one: as never sent, for a claim due before a time
  they name, with their reason on the row, and only once the room shows its bot
  notice was never posted (every email and push goes after that post) and the
  row was reserved over a day ago (so no worker is still on it). The row then
  reads as the engagement workspace's own by-hand settlement does
  (``settle --status failed``).

Everything else is left for a person and counted: a send that is itself
uncertain (``send_failed``), a schedule whose row the caller wrote (the caller
settles it; the engagement workspace's reconcile reads the schedule), and a row
that is not as expected.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

from synapse.api.errors import (
    AuthError,
    InvalidClientTokenError,
    MissingClientTokenError,
)
from synapse.http import RequestTimedOutError, server
from synapse.http.server import respond_with_json
from synapse.http.site import SynapseRequest
from synapse.logging.context import run_in_background
from synapse.module_api import ModuleApi
from twisted.internet import defer
from twisted.internet.error import ConnectError, DNSLookupError
from twisted.web._newclient import ResponseFailed
from twisted.web.resource import Resource

from synapse_pangea_chat.notice_delivery.delivery_log import (
    DeliveryLog,
    DeliveryLogError,
)
from synapse_pangea_chat.notice_delivery.schedule import NoticeSchedule
from synapse_pangea_chat.sentry_capture import capture_exception

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.notice_delivery.reconcile"
)

#: The engagement workspace's no-send reason for a send an operator settled as failed.
SETTLED_REASON = "settled_failed_by_operator"
#: A claim due this long ago has finished running, or never will.
SETTLE_MIN_AGE_MS = 24 * 60 * 60 * 1000
#: What a result must hold for its record to be written (``DeliveryLog.finished``).
RESULT_KEYS = ("category", "channel", "reason", "email", "push_rule_installed")
#: The row's own fields a finished decision keeps (``DeliveryLog._decision``).
ROW_KEYS = ("category", "variant", "copy_key", "notice_event_id", "notice_room_id")
MAX_LIMIT = 500
DEFAULT_LIMIT = 100
OPTIONS = frozenset({"dry_run", "limit", "after", "never_sent_before", "reason"})
DONE = ("finished", "already_finished", "settled_never_sent")
# What a CMS call can fail with: the CMS's own refusal, or the connection.
CMS_ERRORS = (
    DeliveryLogError,
    RequestTimedOutError,
    ConnectError,
    DNSLookupError,
    ResponseFailed,
    defer.TimeoutError,
)


class ReconcileBusy(Exception):
    """Another reconcile is running in this process."""


def plan(
    key: str,
    due_ms: int,
    result: Optional[Dict[str, Any]],
    never_sent_before_ms: Optional[int],
) -> Tuple[str, Any]:
    """What reconciling one unfinished schedule takes, from the schedule alone:
    ``("finish", record id)``, ``("settle", (run id, user id))`` or
    ``("leave", why)``."""
    try:
        parts = json.loads(key)
    except (TypeError, ValueError):
        return "leave", "unexpected"
    if not (
        isinstance(parts, list)
        and len(parts) == 2
        and all(isinstance(part, str) for part in parts)
    ):
        return "leave", "unexpected"
    run_id, user_id = parts
    if run_id.startswith("record:"):
        # NoticeRequest.schedule_key: the caller wrote this row and settles it.
        return "leave", "caller_owned"
    if result is None:
        if never_sent_before_ms is None or due_ms >= never_sent_before_ms:
            return "leave", "no_result"
        return "settle", (run_id, user_id)
    if str(result.get("reason") or "").endswith("send_failed"):
        return "leave", "send_uncertain"
    record_id = result.get("notification_log_id")
    if (
        result.get("log_status") != "pending_reconciliation"
        or not isinstance(record_id, str)
        or not record_id
        or any(field not in result for field in RESULT_KEYS)
    ):
        return "leave", "unexpected"
    return "finish", record_id


class NoticeReconciler:
    def __init__(self, schedule: NoticeSchedule, log: DeliveryLog, clock: Any):
        self._schedule = schedule
        self._log = log
        self._clock = clock
        # One run at a time in this process. Overlapping runs on two workers
        # stay safe: each write is guarded by the row's or schedule's status.
        self._running = False

    async def run(
        self,
        *,
        dry_run: bool,
        limit: int,
        after: Optional[Tuple[int, str]] = None,
        never_sent_before_ms: Optional[int] = None,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Settle what can be settled among the unfinished schedules past
        ``after``, reading at most ``limit`` rows from the CMS. Counts only."""
        if self._running:
            raise ReconcileBusy()
        self._running = True
        try:
            return await self._run(dry_run, limit, after, never_sent_before_ms, reason)
        finally:
            self._running = False

    async def _run(
        self,
        dry_run: bool,
        limit: int,
        after: Optional[Tuple[int, str]],
        never_sent_before_ms: Optional[int],
        reason: Optional[str],
    ) -> Dict[str, Any]:
        outcomes: Counter = Counter()
        reads = 0
        last: Optional[Tuple[int, str]] = None
        stopped = False
        for schedule_id, key, due_ms, result in await self._schedule.unfinished(after):
            action, detail = plan(key, due_ms, result, never_sent_before_ms)
            if action != "leave":
                if reads >= limit:
                    stopped = True
                    break
                reads += 1
                try:
                    if action == "finish":
                        assert result is not None
                        detail = await self._finish(
                            schedule_id, key, detail, result, dry_run
                        )
                    else:
                        assert reason is not None
                        detail = await self._settle(
                            schedule_id, detail, reason, dry_run
                        )
                # silent-ok: the row stays as it was; counted in the answer and logged
                except CMS_ERRORS as error:
                    # A write that reached the CMS before the answer was lost
                    # reads as already finished on the next run.
                    # A connection error's text can carry the URL, which names
                    # the account: log only its type.
                    logger.warning(
                        "Reconcile left schedule %s: %s%s",
                        schedule_id,
                        type(error).__name__,
                        f" {error}" if isinstance(error, DeliveryLogError) else "",
                    )
                    detail = "cms_error"
            logger.info(
                "Reconcile%s schedule %s: %s",
                " (dry run)" if dry_run else "",
                schedule_id,
                detail,
            )
            outcomes[detail] += 1
            last = (due_ms, schedule_id)
        done = {outcome: outcomes.pop(outcome, 0) for outcome in DONE}
        return {
            "dry_run": dry_run,
            "checked": sum(done.values()) + sum(outcomes.values()),
            **done,
            "left": dict(sorted(outcomes.items())),
            "next": f"{last[0]}:{last[1]}" if stopped and last else None,
        }

    async def _finish(
        self,
        schedule_id: str,
        key: str,
        record_id: str,
        result: Dict[str, Any],
        dry_run: bool,
    ) -> str:
        """Write the record the CMS refused, from the result the schedule kept."""
        row = await self._log.get(record_id)
        if row is None:
            return "row_missing"
        stored = row.get("decision") or {}
        if (
            not _same_key(row.get("decision_key"), key)
            or stored.get("category") != result["category"]
        ):
            return "row_mismatch"
        status = (stored.get("delivery") or {}).get("status")
        if status not in ("pending", "complete"):
            return "row_not_pending"
        now = self._now()
        if not dry_run:
            if status == "pending":
                # The notice was posted after the row was reserved: the result
                # holds its event, as a live finish writes it.
                fields = {field: stored.get(field) for field in ROW_KEYS}
                for field in ("notice_event_id", "notice_room_id"):
                    if result.get(field):
                        fields[field] = result[field]
                decision = DeliveryLog.finished(fields, result, "complete")
                decision["delivery"]["reconciled_at"] = now
                await self._log.update(record_id, decision)
            await self._close(
                schedule_id, {**result, "log_status": "complete", "reconciled_at": now}
            )
        # A complete row kept a write the module saw fail: only the schedule was open.
        return "finished" if status == "pending" else "already_finished"

    async def _settle(
        self,
        schedule_id: str,
        key: Tuple[str, str],
        reason: str,
        dry_run: bool,
    ) -> str:
        """Record a claim that never finished as never sent, on the operator's word."""
        row = await self._log.find(*key)
        if row is None:
            return "row_missing"
        stored = row.get("decision") or {}
        delivery = stored.get("delivery") or {}
        record_id = row.get("id")
        if not record_id:
            return "unexpected"
        closed = {
            "category": stored.get("category"),
            "channel": "none",
            "reason": SETTLED_REASON,
            "notification_log_id": str(record_id),
            "log_status": "complete",
            "settled_by": "operator",
        }
        if (
            delivery.get("status") == "failed"
            and delivery.get("settled_by") == "operator"
            and stored.get("no_send_reason") == SETTLED_REASON
        ):
            # An earlier run settled the row and lost the schedule's close.
            if not dry_run:
                await self._close(
                    schedule_id,
                    {**closed, "settled_at": delivery.get("settled_at")},
                )
            return "already_finished"
        if delivery.get("status") != "pending":
            return "row_not_pending"
        reserved_ms = _time_ms(row.get("createdAt"))
        if reserved_ms is None:
            return "unexpected"
        if self._clock.time_msec() - reserved_ms < SETTLE_MIN_AGE_MS:
            # Reserved under a day ago: a worker may still be sending it.
            return "recent_claim"
        posted = await self._schedule.notice_posted(schedule_id)
        if posted:
            return "notice_posted"
        if posted is None:
            return "send_uncertain"
        now = self._now()
        if not dry_run:
            await self._log.update(
                str(record_id),
                {
                    **{field: stored.get(field) for field in ROW_KEYS},
                    "outcome": "skip",
                    "channel": "none",
                    "no_send_reason": SETTLED_REASON,
                    "delivery": {
                        **delivery,
                        "status": "failed",
                        "settled_by": "operator",
                        "reason": reason,
                        "settled_at": now,
                    },
                },
            )
            await self._close(schedule_id, {**closed, "settled_at": now})
        return "settled_never_sent"

    async def _close(self, schedule_id: str, result: Dict[str, Any]) -> None:
        if not await self._schedule.settle(schedule_id, result):
            logger.info("Schedule %s was already closed", schedule_id)

    def _now(self) -> str:
        return datetime.fromtimestamp(
            self._clock.time_msec() / 1000, timezone.utc
        ).isoformat()


def _same_key(found: Any, key: str) -> bool:
    """Whether a row's decision key is this schedule's, however it is spelled."""
    try:
        return isinstance(found, str) and json.loads(found) == json.loads(key)
    except ValueError:
        return False


def _time_ms(value: Any) -> Optional[int]:
    """An ISO time from the CMS, in milliseconds; None when it is not one."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return int(parsed.timestamp() * 1000)


def parse_options(body: Dict[str, Any], now_ms: int) -> Dict[str, Any]:
    """The request body as ``NoticeReconciler.run`` arguments; ValueError when
    it is not one."""
    unknown = sorted(set(body) - OPTIONS)
    if unknown:
        raise ValueError("Unknown fields: " + ", ".join(unknown))
    dry_run = body.get("dry_run", True)
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run must be true or false")
    limit = body.get("limit", DEFAULT_LIMIT)
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_LIMIT
    ):
        raise ValueError(f"limit must be a whole number from 1 to {MAX_LIMIT}")
    options: Dict[str, Any] = {"dry_run": dry_run, "limit": limit}
    after = body.get("after")
    if after is not None:
        due, _, schedule_id = (
            after.partition(":") if isinstance(after, str) else ("", "", "")
        )
        if not due.isdigit() or not schedule_id or len(after) > 128:
            raise ValueError("after must be the next of an earlier answer")
        options["after"] = (int(due), schedule_id)
    before, reason = body.get("never_sent_before"), body.get("reason")
    if before is None:
        if reason is not None:
            raise ValueError("reason goes with never_sent_before")
        return options
    try:
        stamp = datetime.fromisoformat(str(before).replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("never_sent_before must be an ISO time") from error
    if stamp.tzinfo is None:
        raise ValueError("never_sent_before needs a timezone")
    cutoff = int(stamp.timestamp() * 1000)
    if cutoff > now_ms - SETTLE_MIN_AGE_MS:
        raise ValueError("never_sent_before must be a day or more ago")
    if (
        not isinstance(reason, str)
        or not reason.strip()
        or len(reason) > 500
        or "@" in reason
    ):
        raise ValueError(
            "never_sent_before needs a reason of up to 500 characters, with no @"
        )
    options.update(never_sent_before_ms=cutoff, reason=reason.strip())
    return options


def _body(request: SynapseRequest) -> Dict[str, Any]:
    content = request.content.read() if request.content else b""
    try:
        body = json.loads(content) if content else {}
    except ValueError as error:
        raise ValueError("Invalid JSON") from error
    if not isinstance(body, dict):
        raise ValueError("The body must be a JSON object")
    return body


class ReconcileNotices(Resource):
    """``POST /_synapse/client/pangea/v1/reconcile_notices``: settle scheduled
    notices left ``pending_reconciliation`` (``NoticeReconciler``). Server
    admins only. Every field of the body is optional:

    - ``dry_run`` (default true): read the CMS and change nothing.
    - ``limit`` (1-500, default 100): the most rows read from the CMS in this
      call. When the answer's ``next`` is set, send it as ``after`` to go on.
    - ``never_sent_before`` with ``reason``: settle the claims due before this
      ISO time (a day or more ago) that never finished as never sent.

    The answer is counts only; each schedule's outcome is logged by its id."""

    isLeaf = True

    def __init__(
        self, api: ModuleApi, config: "PangeaChatConfig", schedule: NoticeSchedule
    ):
        super().__init__()
        self._api = api
        self._auth = api._hs.get_auth()
        self._clock = api._hs.get_clock()
        self.reconciler = NoticeReconciler(
            schedule, DeliveryLog(api, config), self._clock
        )

    def render_POST(self, request: SynapseRequest):
        run_in_background(self._async_render_POST, request)
        return server.NOT_DONE_YET

    async def _async_render_POST(self, request: SynapseRequest) -> None:
        try:
            requester = await self._auth.get_user_by_req(request)
            if not await self._api.is_user_admin(requester.user.to_string()):
                respond_with_json(
                    request, 403, {"error": "Admin access required"}, send_cors=True
                )
                return
            try:
                options = parse_options(_body(request), self._clock.time_msec())
            except ValueError as error:
                respond_with_json(request, 400, {"error": str(error)}, send_cors=True)
                return
            answer = await self.reconciler.run(**options)
            respond_with_json(request, 200, answer, send_cors=True)
        except ReconcileBusy:
            respond_with_json(
                request,
                409,
                {"error": "A reconcile is already running"},
                send_cors=True,
            )
        # silent-ok: the caller's auth failure, answered 401 (logged at INFO)
        except (AuthError, InvalidClientTokenError, MissingClientTokenError) as error:
            logger.info("Authentication failed: %s", error)
            respond_with_json(
                request,
                401,
                {"error": "Unauthorized", "errcode": "M_UNAUTHORIZED"},
                send_cors=True,
            )
        except Exception as error:  # noqa: BLE001
            logger.warning("Error reconciling scheduled notices", exc_info=True)
            capture_exception(error)
            respond_with_json(
                request, 500, {"error": "Internal server error"}, send_cors=True
            )
