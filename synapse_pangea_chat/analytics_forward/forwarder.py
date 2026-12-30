"""The forwarder loop: tail the event stream from a durable cursor, deliver.

One code path for live traffic and catch-up. ``on_new_event`` only wakes the
loop; the loop reads the next forwarded events above the cursor from
Synapse's own tables, sends them with any changed profiles, and stores the
new cursor only once the ingest has acknowledged the batch, which it does only
after committing it. Nothing is held in memory: during an outage the backlog
stays in Synapse's tables and the loop resumes from the cursor, retrying
forever with a capped backoff. A batch re-sent after a crash is a no-op at the
ingest, whose every write is idempotent.

Safety incidents ride the same batches (admin-dash#300): every incident write
marks an outbox in its own transaction, each step carries up to
``SAFETY_BATCH_MAX`` marked incidents, and the acknowledgement clears the
stored ones and parks the refused ones. Every batch carries ``safety_backlog``
and ``safety_order`` so the ingest can tell a caught-up feed from a lagging
one. Reconciliation on every start and daily re-marks everything changed
since the acked watermark and every parked incident; it never holds back the
analytics stream (a failed one is retried at the next poll, and every batch
says backlog until it lands).
"""

from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable, List, Optional, Set, Tuple

from synapse.api.errors import LimitExceededError

from synapse_pangea_chat.analytics_forward import metrics
from synapse_pangea_chat.analytics_forward.config import START_AT_CURRENT
from synapse_pangea_chat.analytics_forward.consent import COURSE_PLAN_TYPE
from synapse_pangea_chat.analytics_forward.wire import (
    BadAck,
    check_ack,
    check_safety_ack,
    event_record,
    incident_record,
    ingest_body,
    is_forwarded,
    profile_record,
)
from synapse_pangea_chat.moderation.log_safety import error_site, report_failure

logger = logging.getLogger("synapse.modules.synapse_pangea_chat.analytics_forward")

#: How far ``profiles_clean_before`` trails the read. A profile change is
#: written, then the callback marks the outbox, then that commits; a read in
#: between must not report the change as delivered. Milliseconds cover the
#: real gap; two seconds is the margin.
PROFILE_CLOCK_GRACE_MS = 2000
MIN_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 60.0
#: How long an owed join may keep failing before it is reported. A teacher
#: with many owed joins waits minutes for Synapse's join limit as a matter of
#: course; one still not made after this long needs a person.
JOIN_REPORT_AFTER_MS = 15 * 60 * 1000
#: The pause between reads while events keep arriving, so a busy homeserver
#: costs a few indexed reads a second rather than one per event.
BUSY_PAUSE_SECONDS = 0.25
#: The whole exchange, body included, both attempts together (half each).
#: A last resort: a body that never ends must not stall the loop.
REQUEST_TIMEOUT_SECONDS = 60.0
#: Connecting to the ingest; well under the overall cap, so an unreachable
#: ingest fails fast and the loop's backoff takes over.
CONNECT_TIMEOUT_SECONDS = 5
#: The largest answer read. The ingest's acknowledgement is a few dozen bytes;
#: anything bigger is not it, and is refused without being buffered.
MAX_ANSWER_BYTES = 64 * 1024
#: Incidents per batch. A text can be an event's whole 64 KB, so twenty keep
#: one POST bounded; the rest follow at the busy pace.
SAFETY_BATCH_MAX = 20
#: The most events the ingest takes in one batch (admin-dash-api
#: ``matrix_ingest_router._MAX_RECORDS``); a larger batch is refused whole.
INGEST_MAX_EVENTS = 1000


def _carries_room_state(event: Any) -> bool:
    """A room's create, and the plan that makes a space a course, go out with
    the room's current state (``Forwarder.step``)."""
    if not event.is_state() or event.get_state_key() != "":
        return False
    return event.type in ("m.room.create", COURSE_PLAN_TYPE)


class DeliveryError(Exception):
    """The ingest did not acknowledge the batch. ``reason`` is a metric label."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


class Forwarder:
    def __init__(
        self,
        *,
        store: Any,
        post: Callable[[dict], Awaitable[Any]],
        consent: Any,
        clock_ms: Callable[[], int],
        sleep: Callable[[float], Awaitable[None]],
        run_in_background: Callable[[Callable[[], Awaitable[None]]], Any],
        batch_max: int,
        poll_seconds: int,
        start_position: Any = START_AT_CURRENT,
    ) -> None:
        self._store = store
        self._post = post
        self._consent = consent
        self._clock_ms = clock_ms
        self._sleep = sleep
        self._run_in_background = run_in_background
        self._batch_max = batch_max
        self._poll_ms = poll_seconds * 1000
        self._start_position = start_position
        self._cursor: Optional[int] = None
        self._last_post_ms: Optional[int] = None
        #: The highest stream position of a join made for a consented invite
        #: that the ingest has not yet been told about.
        self._fence = 0
        #: Consented invites whose join is owed: every invite into an analytics
        #: room seen in the stream or found pending. A separate worker task
        #: runs the proof and joins; until it has an answer for an invite, the
        #: invite is named in every batch (``pending_accepts``) so the ingest
        #: holds that teacher's Refresh. Delivery never waits on a join.
        self._owed: Set[Tuple[str, str]] = set()
        #: Owed invites seen again while their proof was running: proven again
        #: before release, so an older answer never clears a newer invite.
        self._seen_again: Set[Tuple[str, str]] = set()
        #: Grows whenever the owed set changes, so the ingest keeps only the
        #: newest set even when an older request lands late. Stored before any
        #: batch carrying it is sent, and bumped past the stored value on
        #: start, so a rev after a restart is newer than any sent before it.
        self._rev = 0
        self._saved_rev = 0
        self._failures = 0
        #: The second half of ``safety_order``: the read time, kept strictly
        #: increasing within this process (the first half orders processes).
        self._last_order_ms = 0
        #: A safety reconciliation that failed and is still owed; while it
        #: is, every batch says ``safety_backlog``.
        self._reconcile_due = False
        self._last_reconcile_try_ms: Optional[int] = None
        self._running = False
        self._woken = False
        self._send_due = False

    @property
    def cursor(self) -> Optional[int]:
        return self._cursor

    @property
    def poll_ms(self) -> int:
        return self._poll_ms

    async def start(self) -> None:
        """Before anything is sent: re-send every profile, load the cursor,
        accept invites that were pending before the stream reaches them."""
        await self._store.mark_all_for_resend()
        # Before the cursor is set, like the profile re-send; a failure never
        # fails the start (the analytics stream must not wait on it).
        await self._reconcile_safety()
        if self._start_position == START_AT_CURRENT:
            initial = self._store.head()
        else:
            initial = int(self._start_position)
        cursor = await self._store.load_cursor(initial)
        # A consented join made before a restart may never have had its fence
        # delivered; any self-join into an analytics room still above the
        # cursor is fenced again (over-fencing only delays a Refresh).
        self._fence = max(
            self._fence, await self._store.undelivered_analytics_join(cursor)
        )
        # Every pending invite owed first, and a failed read fails the start
        # (which is retried): until the cursor is set, wake() sends nothing,
        # so no batch goes out without every owed join named in it.
        self._saved_rev = await self._store.load_pending_rev()
        self._rev = self._saved_rev + 1
        await self.scan_pending_invites()
        self._cursor = cursor
        logger.info("analytics forwarder starting at stream position %d", cursor)
        metrics.ACTIVE.set(1)
        self.wake()

    async def scan_pending_invites(self) -> None:
        """Owe the proof for every current pending invite into an analytics
        room. Raises if the read fails."""
        for room_id, user_id in await self._store.pending_analytics_invites():
            self._owe(room_id, user_id)

    async def daily_scan(self) -> None:
        try:
            await self.scan_pending_invites()
        except Exception:  # silent-ok: logged; what is already owed stays owed
            logger.exception("analytics forwarder: pending invite scan failed")
        await self._reconcile_safety()

    async def _reconcile_safety(self) -> None:
        """Re-mark the incidents the ingest may not hold. Never raises."""
        self._last_reconcile_try_ms = self._clock_ms()
        try:
            await self._store.reconcile_incidents()
        except (
            Exception
        ) as exc:  # silent-ok: reported; retried each poll, batches say backlog
            # Type and site, not a traceback: Sentry would ship each frame's
            # locals, and this path holds incident rows.
            logger.warning(
                "analytics forwarder: safety reconciliation failed at %s (%s)",
                error_site(exc),
                type(exc).__name__,
            )
            report_failure(
                "safety.forward.reconcile_failed",
                "safety incident reconciliation failed; the Safety page reads "
                "Couldn't refresh until it succeeds",
                exc,
            )
            self._reconcile_due = True
            return
        self._reconcile_due = False

    def _owe(self, room_id: str, user_id: str) -> None:
        if (room_id, user_id) in self._owed:
            self._seen_again.add((room_id, user_id))
            return
        self._owed.add((room_id, user_id))
        self._rev += 1
        # One task per invite: a join that hangs holds only its own invite.
        self._run_in_background(lambda: self.answer(room_id, user_id))

    async def answer(self, room_id: str, user_id: str) -> None:
        """Run the proof and join for one owed invite, retrying failures with
        a growing pause until there is an answer. The stream never waits on
        this."""
        failures = 0
        failing_since_ms = 0
        while True:
            self._seen_again.discard((room_id, user_id))
            try:
                verdict, position = await self._consent.accept_if_consented(
                    room_id, user_id
                )
            except Exception as exc:  # silent-ok: still owed; reported if it lasts
                metrics.CONSENT.labels(verdict="error").inc()
                if failures == 0:
                    failing_since_ms = self._clock_ms()
                failures += 1
                wait = self._join_backoff(exc, failures, failing_since_ms)
                await self._sleep(wait)
                continue
            failures = 0
            metrics.CONSENT.labels(verdict=verdict).inc()
            # Every join's position is fenced, even one whose invite is then
            # proven again; fence first, then release (a batch reads both).
            if position > self._fence:
                self._fence = position
            if (room_id, user_id) in self._seen_again:
                continue  # seen again meanwhile: prove the newer invite
            break
        self._owed.discard((room_id, user_id))
        self._rev += 1
        self.wake()

    def _join_backoff(
        self, exc: Exception, failures: int, failing_since_ms: int
    ) -> float:
        """The pause before an owed join is tried again: one poll, doubling to
        the cap, and never less than Synapse's join limit asks for."""
        # Type and site, not a traceback: Sentry would ship each frame's
        # locals, which hold Matrix ids.
        logger.warning(
            "analytics forwarder: consented-invite join failed at %s (%s); retrying",
            error_site(exc),
            type(exc).__name__,
        )
        if self._clock_ms() - failing_since_ms >= JOIN_REPORT_AFTER_MS:
            # One reason per cause, so that a long rate limit does not
            # throttle the report of a real fault.
            cause = "rate_limited" if isinstance(exc, LimitExceededError) else "failed"
            report_failure(
                f"analytics_forward.join_{cause}",
                "a teacher has waited over 15 minutes to be joined to a "
                "student's analytics room; their Refresh is held until then",
                exc,
            )
        doublings = min(failures - 1, 6)
        wait = min(MAX_BACKOFF_SECONDS, self._poll_ms / 1000 * 2**doublings)
        if isinstance(exc, LimitExceededError) and exc.retry_after_ms:
            wait = max(wait, exc.retry_after_ms / 1000)
        return wait

    # -- the loop -----------------------------------------------------------

    def wake(self, send: bool = False) -> None:
        """Called on every forwarded event and on the poll timer. No I/O.

        ``send``: a head read saw something undelivered; the next step sends
        a batch even if nothing is left to carry, so the barrier it read is
        met by a batch read after it (coalesced: one batch per burst)."""
        if self._cursor is None:
            return
        self._woken = True
        if send:
            self._send_due = True
        if not self._running:
            self._running = True
            self._run_in_background(self.drain)

    async def drain(self) -> None:
        try:
            while True:
                self._woken = False
                try:
                    more = await self.step()
                except Exception as exc:
                    await self._sleep(self._backoff(exc))
                    continue
                self._failures = 0
                # Every read is followed by the pause, and a wake-up during it
                # joins this run rather than starting another: at most a few
                # reads a second, catch-up and live traffic alike.
                await self._sleep(BUSY_PAUSE_SECONDS)
                if not (more or self._woken):
                    return
        finally:
            self._running = False

    def _backoff(self, exc: Exception) -> float:
        reason = exc.reason if isinstance(exc, DeliveryError) else "error"
        metrics.FAILURES.labels(reason=reason).inc()
        self._failures += 1
        if reason == "auth":
            # A wrong secret is a config error: nothing gets through until an
            # operator fixes it, so it is logged loudly and retried slowly.
            logger.error(
                "analytics forwarder: the ingest refused the shared secret; "
                "check analytics_forward.secret on both sides"
            )
            return MAX_BACKOFF_SECONDS
        # While delivery is stalled the dashboard falls behind and every Safety
        # page reads "Couldn't refresh": reported at most every 15 minutes.
        if isinstance(exc, DeliveryError):
            # The detail is fixed text: an exception type, an HTTP status or
            # the acknowledgement check that failed.
            logger.warning("analytics forwarder: delivery failed: %s", exc)
            report_failure(
                "safety.forward.delivery_failed",
                "analytics forwarder delivery failed; the dashboard and every "
                "Safety page fall behind",
                tags={"cause": reason, "detail": str(exc)},
            )
        else:
            # Type and site, not a traceback: Sentry would ship each frame's
            # locals, and a step holds learner text and Matrix ids.
            logger.warning(
                "analytics forwarder: step failed at %s (%s)",
                error_site(exc),
                type(exc).__name__,
            )
            report_failure(
                "safety.forward.step_failed",
                "analytics forwarder step failed; the dashboard and every "
                "Safety page fall behind",
                exc,
            )
        # The exponent is capped before it is used: a long outage counts
        # thousands of failures, and 2.0 ** 1024 overflows.
        doublings = min(self._failures - 1, 6)
        return min(MAX_BACKOFF_SECONDS, MIN_BACKOFF_SECONDS * 2**doublings)

    async def step(self) -> bool:
        """Read, send, and on acknowledgement advance. True when more is waiting."""
        assert self._cursor is not None
        head = self._store.head()
        events, reached = await self._store.read_events(
            self._cursor, head, self._batch_max
        )
        records: List[dict] = []
        # Only the rooms the dashboard reads; a DM's events never leave.
        course_rooms = await self._store.course_rooms(
            {event.room_id for event in events}
        )
        # A read can land between createRoom's first events and the rest of
        # its initial state (admin-dash-api#504). The room's create goes out
        # with the room's current state, so the dashboard never holds a new
        # room without its plan; the later re-send is a no-op there.
        # A course space is a course only once its plan is in current state,
        # so a read in that window skipped its create and the creator's join
        # as no course's; the plan goes out with the room's current state too,
        # which carries them. Every plan does, not only the first: a re-send
        # is a no-op at the ingest and plans are rare.
        # The ingest refuses a batch of more than INGEST_MAX_EVENTS events, so
        # the batch ends before an event whose state would not fit; the cut
        # events go in the next batch and the cursor stops before them.
        kept: List[Any] = []
        added: List[Any] = []
        seen: Set[str] = set()
        for event in events:
            extra: List[Any] = []
            if event.room_id in course_rooms and _carries_room_state(event):
                for state in await self._store.current_state(event.room_id):
                    if state.event_id not in seen and state.event_id != event.event_id:
                        extra.append(state)
                if len(extra) >= INGEST_MAX_EVENTS:
                    logger.warning(
                        "analytics forwarder: a room has %d state events; "
                        "only its oldest %d go with its %s",
                        len(extra),
                        INGEST_MAX_EVENTS - 1,
                        event.type,
                    )
                    extra = extra[: INGEST_MAX_EVENTS - 1]
            if kept and len(kept) + len(added) + 1 + len(extra) > INGEST_MAX_EVENTS:
                reached = int(kept[-1].internal_metadata.stream_ordering)
                break
            kept.append(event)
            added.extend(extra)
            seen.update(state.event_id for state in extra)
        cut = len(kept) < len(events)
        sent: Set[str] = set()
        for event in [*kept, *added]:
            if event.event_id in sent:
                continue
            sent.add(event.event_id)
            state_key = event.get_state_key() if event.is_state() else None
            if not is_forwarded(event.type, state_key):
                continue
            if event.room_id not in course_rooms:
                continue
            records.append(event_record(event))
            if (
                event.type == "m.room.member"
                and event.content.get("membership") == "invite"
                and state_key is not None
            ):
                # Owed, not joined here: the worker answers it, and this batch
                # already names it, so the ingest waits for the answer.
                self._owe(event.room_id, state_key)

        read_ms = self._clock_ms()
        if self._reconcile_due and (
            self._last_reconcile_try_ms is None
            or read_ms - self._last_reconcile_try_ms >= self._poll_ms
        ):
            await self._reconcile_safety()
        dirty, oldest_rest, marks, safety_more = await self._store.dirty_outboxes(
            self._batch_max, SAFETY_BATCH_MAX
        )
        heartbeat_due = (
            self._last_post_ms is None or read_ms - self._last_post_ms >= self._poll_ms
        )
        fence, owed, rev = self._fence, sorted(self._owed), self._rev
        full = cut or len(events) >= self._batch_max
        send_due, self._send_due = self._send_due, False
        if not (
            records or dirty or marks or fence or full or heartbeat_due or send_due
        ):
            return False

        profiles = await self._store.profiles([user_id for user_id, _ in dirty])
        # Every change at or before (clean_before + grace) is delivered once
        # this batch is: an undelivered one at oldest_rest keeps it below.
        oldest_change = (
            read_ms if oldest_rest is None else min(oldest_rest - 1, read_ms)
        )
        clean_before = oldest_change - PROFILE_CLOCK_GRACE_MS
        # A mark whose incident row is gone carries nothing and is cleared.
        incidents = [m for m in marks if m.incident is not None]
        if len(incidents) < len(marks):
            report_failure(
                "safety.forward.orphan_mark",
                "safety outbox marks with no incident row were cleared",
                counts={"orphans": len(marks) - len(incidents)},
            )
        sent_ids = {m.incident_id for m in incidents}
        order_ms = max(read_ms, self._last_order_ms + 1)
        self._last_order_ms = order_ms
        body = ingest_body(
            events=records,
            profiles=[
                profile_record(user_id, revision, profiles.get(user_id))
                for user_id, revision in dirty
            ],
            delivered_through=reached,
            profiles_clean_before=clean_before,
            accept_join_pos=fence or None,
            pending_accepts=owed,
            pending_accepts_rev=rev,
            safety_incidents=[
                incident_record(m.incident, m.revision) for m in incidents
            ],
            # rev is stored before the send (below) and bumped past the stored
            # value on start, so a newer process's batches order after an
            # older one's; order_ms orders them within this process.
            safety_order=(rev, order_ms),
            safety_backlog=safety_more or self._reconcile_due,
        )
        if rev > self._saved_rev:
            await self._store.save_pending_rev(rev)
            self._saved_rev = rev
        try:
            response = await self._post(body)
            try:
                rejected = check_ack(response, reached)
                safety_rejected = check_safety_ack(response, sent_ids)
            except BadAck as exc:
                raise DeliveryError("bad_ack", str(exc)) from exc
            accepted = [m for m in marks if m.incident_id not in safety_rejected]
            await self._store.advance(
                reached,
                dirty,
                clean_before,
                incidents_accepted=[(m.incident_id, m.revision) for m in accepted],
                incidents_parked=[
                    (m.incident_id, m.revision)
                    for m in marks
                    if m.incident_id in safety_rejected
                ],
                # Over the stored ones only: a parked one is re-marked anyway.
                safety_watermark=max(
                    (m.incident.updated_ms for m in accepted if m.incident),
                    default=None,
                ),
            )
        except Exception:
            if send_due:
                self._send_due = True  # still owed to the head read
            raise
        self._cursor = max(self._cursor, reached)
        self._last_post_ms = read_ms
        if self._fence == fence:
            self._fence = 0
        if rejected:
            metrics.REJECTED.inc(rejected)
        if incidents:
            metrics.SAFETY_SENT.inc(len(incidents))
        if safety_rejected:
            # Ids only reach the log, never a word of an incident.
            metrics.SAFETY_PARKED.inc(len(safety_rejected))
            logger.warning(
                "analytics forwarder: the ingest refused %d safety incident(s), "
                "parked until the next reconciliation: %s",
                len(safety_rejected),
                ", ".join(sorted(safety_rejected)),
            )
            report_failure(
                "safety.forward.incident_refused",
                "the dashboard refused safety incidents; they are missing from "
                "the Safety page until the next reconciliation",
                counts={"refused": len(safety_rejected)},
            )
        metrics.LAG.set(max(0, head - self._cursor))
        return full or len(dirty) >= self._batch_max or safety_more


def refresh_barrier(
    forwarded_head: int,
    any_dirty: bool,
    delivered_clean: Optional[int],
    now_ms: int,
) -> Tuple[int, int]:
    """(barrier_pos, barrier_time) for a Refresh read at ``now_ms``.

    A Refresh is ready once the ingest holds ``delivered_through >=
    barrier_pos`` and ``profiles_clean_before >= barrier_time``. Both name
    only what is not yet delivered, so an idle forwarder costs no wait:

    * ``barrier_pos`` is the newest FORWARDED event at or below the persisted
      head; events of other types move the head and never need a batch.
    * With any profile change undelivered, ``barrier_time`` is what a batch
      read at ``now_ms`` with every row dirty now delivered reports: only a
      batch read at or after now passes it (a row dirty since the startup
      re-send included; a value acknowledged before a restart never does).
      With none, it is what the ingest already holds.
    """
    if any_dirty:
        return forwarded_head, now_ms - PROFILE_CLOCK_GRACE_MS
    if delivered_clean is not None:
        return forwarded_head, delivered_clean
    return forwarded_head, now_ms - PROFILE_CLOCK_GRACE_MS


def read_capped_body(response: Any, limit: int) -> Any:
    """A Deferred of the response body, or of ``None`` once it exceeds ``limit``
    bytes (the connection is then aborted and the rest never read).

    Like Twisted's ``readBody``, cancelling it aborts the connection, so an
    attempt cut at its timeout leaves no stalled connection open; Synapse's
    ``read_body_with_max_size`` has no canceller.
    """
    from io import BytesIO

    from twisted.internet import defer, protocol
    from twisted.python.failure import Failure
    from twisted.web.client import ResponseDone

    class _CappedBody(protocol.Protocol):
        def __init__(self) -> None:
            self.buffer = BytesIO()
            self.length = 0

        def dataReceived(self, data: bytes) -> None:
            if result.called:
                return
            self.length += len(data)
            if self.length > limit:
                result.callback(None)
                if self.transport is not None:
                    self.transport.abortConnection()
                return
            self.buffer.write(data)

        def connectionLost(self, reason: Failure = protocol.connectionDone) -> None:
            if result.called:
                return
            if reason.check(ResponseDone):
                result.callback(self.buffer.getvalue())
            else:
                result.errback(reason)

    body = _CappedBody()

    def cancel(_: Any) -> None:
        if body.transport is not None:
            body.transport.abortConnection()

    result: "defer.Deferred[Any]" = defer.Deferred(cancel)
    response.deliverBody(body)
    return result


def make_ingest_agent(reactor: Any) -> Any:
    """The HTTP agent for the ingest: no idle connection is kept.

    A pooled keep-alive connection that the server closes for idleness just
    as a request is written on it can swallow that request until the overall
    timeout (seen locally against uvicorn's 5 s keep-alive, with a 5 s poll).
    At about one POST a second a fresh connection costs nothing, and there is
    no idle connection left to go stale.
    """
    from twisted.web.client import Agent, HTTPConnectionPool

    return Agent(
        reactor,
        connectTimeout=CONNECT_TIMEOUT_SECONDS,
        pool=HTTPConnectionPool(reactor, persistent=False),
    )


def make_http_poster(
    agent: Any, url: str, secret: str, clock: Any
) -> Callable[[dict], Awaitable[Any]]:
    """POST a body to the ingest; the parsed answer, or :class:`DeliveryError`.

    Only a 200 is an answer, and only its first ``MAX_ANSWER_BYTES`` are
    read. A request that fails before any answer (a lost
    or refused connection) is sent once more at once, on a new connection:
    the ingest is idempotent. The whole exchange, body included, is capped at
    ``REQUEST_TIMEOUT_SECONDS`` as a last resort.
    """
    from io import BytesIO

    from synapse.logging.context import make_deferred_yieldable, run_in_background
    from synapse.util.async_helpers import timeout_deferred
    from synapse.util.json import json_encoder
    from twisted.web.client import FileBodyProducer
    from twisted.web.http_headers import Headers

    uri = url.encode("ascii")
    headers = Headers(
        {
            b"Content-Type": [b"application/json"],
            b"Authorization": [b"Bearer " + secret.encode("utf-8")],
        }
    )

    async def post(body: dict) -> Any:
        # Synapse's encoder: event content may be an immutabledict.
        data = json_encoder.encode(body).encode("utf-8")

        async def once() -> Any:
            response = await make_deferred_yieldable(
                agent.request(b"POST", uri, headers, FileBodyProducer(BytesIO(data)))
            )
            # None when the answer is too big to be the acknowledgement: an
            # answer came back, so it is not re-sent.
            content = await make_deferred_yieldable(
                read_capped_body(response, MAX_ANSWER_BYTES)
            )
            return response.code, content

        async def attempt() -> Any:
            # Each attempt is bounded on its own and cancelled at its bound,
            # so a re-send never outlives a cap that was meant for it.
            return await make_deferred_yieldable(
                timeout_deferred(
                    # run_in_background keeps the logcontext rules across the
                    # timeout wrapper; ensureDeferred lost the context.
                    deferred=run_in_background(once),
                    timeout=REQUEST_TIMEOUT_SECONDS / 2,
                    clock=clock,
                )
            )

        try:
            try:
                code, content = await attempt()
            except Exception:  # silent-ok: no answer came back; sent once more at once
                logger.info(
                    "analytics forwarder: no answer; retrying on a new connection"
                )
                code, content = await attempt()  # the last: its failure is final
        except Exception as exc:
            raise DeliveryError("http", type(exc).__name__) from exc
        if code in (401, 403):
            raise DeliveryError("auth", f"HTTP {code}")
        if code != 200:
            raise DeliveryError("http", f"HTTP {code}")
        if content is None:
            raise DeliveryError(
                "bad_ack", f"answer is larger than {MAX_ANSWER_BYTES} bytes"
            )
        try:
            return json.loads(content)
        except ValueError as exc:
            raise DeliveryError("bad_ack", "answer is not JSON") from exc

    return post
