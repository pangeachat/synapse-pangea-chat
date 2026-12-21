"""The student invitation routes (CONTRACTS C2.1-C2.3) and their handlers.

Base path ``/_synapse/client/pangea/v1``. Teacher routes take the teacher's own
token and require course admin (power level 100 in the course space,
re-checked on every request; room-version creators count); every refusal is
the one 403 body, so a route is no oracle for which rooms exist. Student
routes take the student's own token. ``hint`` is
public and limited per client IP.

Order of checks, as ``course_member_emails``: token (401), rate limit (429),
input (400), course admin (403), then the route. Emails travel only in POST
bodies, in responses to course admins, and in ``hint``'s answer to whoever
holds a live invitation's id. Nothing here logs an address, or a request body,
or an exception's message.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    NamedTuple,
    Optional,
    Protocol,
    Tuple,
    Union,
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
from synapse.types import Requester, RoomID
from synapse.util.threepids import validate_email
from twisted.internet.error import ConnectError, DNSLookupError
from twisted.mail.smtp import SMTPClientError, SMTPConnectError, SMTPDeliveryError
from twisted.web.resource import Resource

from synapse_pangea_chat.notice_delivery.rate_limit import SlidingWindowRateLimiter
from synapse_pangea_chat.protected_refusal import refusal_body
from synapse_pangea_chat.sentry_capture import capture_throttled
from synapse_pangea_chat.smtp_refusal import recipient_refused
from synapse_pangea_chat.student_invitations.accounts import Accounts, email_key
from synapse_pangea_chat.student_invitations.approvals import Approvals
from synapse_pangea_chat.student_invitations.claim import (
    NEEDS_CONSENT,
    ClaimJoinFailed,
    StudentClaims,
    now_ms,
)
from synapse_pangea_chat.student_invitations.events import ACTIONS
from synapse_pangea_chat.student_invitations.hint_lookup import (
    hintable,
    mask_email,
    plausible_id,
)
from synapse_pangea_chat.student_invitations.report import log_id, report_failure
from synapse_pangea_chat.student_invitations.store import (
    ALREADY_CLAIMED_IN_COURSE,
    CLAIMED,
    DECISION_DENIED,
    LIVE_STATES,
    NOT_LIVE,
    STATE_INVITED,
    STATE_JOINED,
    StudentInvitationStore,
)

logger = logging.getLogger("synapse.module.synapse_pangea_chat.student_invitations.api")

PREFIX = "/_synapse/client/pangea/v1/"
MAX_ADD = 500
MAX_SEND = 50
# A mail outage that fails every teacher's send reaches Sentry at most once in
# this window per process, by its reason code and error type only.
FAILURE_REPORT_EVERY_SECONDS = 900.0
SOURCES_ADDED = ("manual", "csv")
SOURCE_MEMBER = "member"
# Not a full RFC 5322 check: one "@", no spaces, a dot in the domain. Synapse
# canonicalises the rest the way it stores verified addresses.
_EMAIL_SHAPE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_MAX_BODY_BYTES = 256 * 1024
# How far ahead a send can be set: a course planned a year out at most.
MAX_SEND_AHEAD_MS = 366 * 24 * 60 * 60 * 1000

Result = Tuple[int, Dict[str, Any]]

UNAUTHORIZED = {"error": "Unauthorized", "errcode": "M_UNAUTHORIZED"}
RATE_LIMITED = {"error": "Rate limited", "errcode": "M_LIMIT_EXCEEDED"}
FORBIDDEN = {"error": "Forbidden: course admin required", "errcode": "M_FORBIDDEN"}
NOT_FOUND = {"error": "Not found", "errcode": "M_NOT_FOUND"}
INTERNAL = {"error": "Internal server error"}
NO_CLASS_CODE: Tuple[int, Dict[str, Any]] = (
    400,
    {"error": "Course has no class code", "errcode": "ORG.PANGEA.NO_JOIN_CODE"},
)


def _bad(message: str, **extra: Any) -> Result:
    return 400, {"error": message, "errcode": "M_INVALID_PARAM", **extra}


def _conflict(errcode: str, message: str) -> Result:
    return 409, {"error": message, "errcode": errcode}


_NOT_LIVE = ("ORG.PANGEA.INVITATION_NOT_LIVE", "Invitation is not live")
_ALREADY = (
    "ORG.PANGEA.ALREADY_CLAIMED_IN_COURSE",
    "Account already holds an invitation in this course",
)


class CourseAdmins(Protocol):
    async def is_course_admin(self, room_id: str, user_id: str) -> bool: ...


class CourseRooms(Protocol):
    async def course_name(self, room_id: str) -> Optional[str]: ...

    async def access_code(self, room_id: str) -> Optional[str]: ...

    async def membership(self, room_id: str, user_id: str) -> Optional[str]: ...


class Mailer(Protocol):
    async def send_invite(self, row: Dict[str, Any], access_code: str) -> None: ...


def valid_room_id(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value:
        return None
    try:
        RoomID.from_string(value)
    # silent-ok: validation only - the caller answers 400 for an invalid id
    except Exception:
        return None
    return value


def _string(value: Any, limit: int = 255) -> Optional[str]:
    if isinstance(value, str) and 0 < len(value) <= limit:
        return value
    return None


def _count(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _future_ms(value: Any, now: int) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if now < value <= now + MAX_SEND_AHEAD_MS else None


def _send_items(items: Any) -> Tuple[List[Tuple[str, int]], Optional[Result]]:
    """(invitation id, expected send count) per item, or the 400 to answer."""
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_SEND:
        return [], _bad(f"'items' must be a list of 1 to {MAX_SEND} items")
    parsed: List[Tuple[str, int]] = []
    for item in items:
        ident = _string(item.get("invitation_id")) if isinstance(item, dict) else None
        expected = _count(item.get("expected_send_count")) if ident else None
        if ident is None or expected is None:
            return [], _bad("Each item needs 'invitation_id' and 'expected_send_count'")
        parsed.append((ident, expected))
    return parsed, None


def parse_email(value: Any) -> Optional[Tuple[str, str]]:
    """(as entered, trimmed; canonical key) or None if not an email."""
    if not isinstance(value, str):
        return None
    entered = value.strip()
    if not _EMAIL_SHAPE.fullmatch(entered):
        return None
    try:
        key = validate_email(entered)
    # silent-ok: an invalid address is reported by index, never echoed
    except ValueError:
        return None
    return entered, key


def invitation_view(
    row: Dict[str, Any],
    pending_count: int = 0,
    same_student_as: Optional[str] = None,
) -> Dict[str, Any]:
    view = _view_fields(row, pending_count, same_student_as)
    if row["source"] == SOURCE_MEMBER:
        # The course member this "Invite to a seat" row was made for, so the
        # roster can join the two. Never the address.
        view["user_id"] = row["member_user_id"]
    return view


def _view_fields(
    row: Dict[str, Any], pending_count: int, same_student_as: Optional[str]
) -> Dict[str, Any]:
    return {
        "invitation_id": row["id"],
        "room_id": row["course_room_id"],
        "email": row["email"],
        "state": row["state"],
        "source": row["source"],
        "invited_by": row["invited_by"],
        "claimant": row["claimant"],
        "send_count": row["send_count"],
        "last_sent_at_ms": row["last_sent_at_ms"],
        "created_at_ms": row["created_at_ms"],
        "joined_at_ms": row["joined_at_ms"],
        # A row claimed or revoked while waiting keeps its value, unused.
        "send_at_ms": row["send_at_ms"] if row["state"] == STATE_INVITED else None,
        "canvas_identity": row["lti_user_id"] is not None,
        "pending_count": pending_count if row["state"] == STATE_INVITED else 0,
        "same_student_as": same_student_as if row["state"] == STATE_INVITED else None,
    }


class _PageQuery(NamedTuple):
    from_ms: Optional[int]
    to_ms: Optional[int]
    before: Optional[Tuple[int, str]]


def _page_query(query: Any) -> Tuple[Optional[_PageQuery], Result]:
    """A ledger read's ``from``, ``to`` and ``cursor``, or the 400 to send."""
    bounds: Dict[str, Optional[int]] = {}
    for name in ("from", "to"):
        raw = query.get(name)
        if raw is None:
            bounds[name] = None
        elif isinstance(raw, str) and raw.isdigit() and len(raw) <= 15:
            bounds[name] = int(raw)
        else:
            return None, _bad(f"'{name}' must be milliseconds since the epoch")
    cursor = query.get("cursor")
    before = None
    if cursor is not None:
        before = _parse_cursor(cursor)
        if before is None:
            return None, _bad("'cursor' is not valid")
    return _PageQuery(bounds["from"], bounds["to"], before), (200, {})


def _page_body(
    events: List[Dict[str, Any]], after: Optional[Tuple[int, str]]
) -> Dict[str, Any]:
    return {
        "events": events,
        "next_cursor": f"{after[0]}.{after[1]}" if after is not None else None,
    }


def _parse_cursor(value: Any) -> Optional[Tuple[int, str]]:
    """A T12 cursor, ``<ts_ms>.<event_id>``, or None if malformed."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    ts, separator, event_id = value.partition(".")
    if not separator or not ts.isdigit() or len(ts) > 15 or not event_id:
        return None
    return int(ts), event_id


def send_failure(error: BaseException) -> str:
    if isinstance(error, SMTPDeliveryError) and 500 <= int(error.code or 0) < 600:
        return "address_rejected"
    return "mail_error"


def not_delivered(error: BaseException) -> bool:
    """True only when the mail server cannot have accepted the message."""
    if isinstance(error, (ConnectError, DNSLookupError, SMTPConnectError)):
        return True
    return isinstance(error, SMTPClientError) and 400 <= int(error.code or 0) < 500


def held_for_recipient(error: BaseException) -> bool:
    """True when the mail server turned away this one address for now, as with a
    full mailbox: it read the address and answered 4xx. Refused before any address
    was read, or told to close (421), it is the whole server's answer. Delivery
    never began, so ``not_delivered`` holds too."""
    if not isinstance(error, SMTPDeliveryError):
        return False
    answers = error.addresses or ()
    return bool(answers) and all(
        400 <= code < 500 and code != 421 for _, code, _ in answers
    )


class StudentInvitationHandlers:
    """Each route as a function of the caller and its parsed input, returning
    (status, body)."""

    def __init__(
        self,
        *,
        store: StudentInvitationStore,
        claims: StudentClaims,
        approvals: Approvals,
        accounts: Accounts,
        admins: CourseAdmins,
        rooms: CourseRooms,
        mailer: Mailer,
        new_id: Callable[[], str] = lambda: secrets.token_urlsafe(16),
    ) -> None:
        self._store = store
        self._claims = claims
        self._approvals = approvals
        self._accounts = accounts
        self._admins = admins
        self._rooms = rooms
        self._mailer = mailer
        self._new_id = new_id

    async def _admin_room(self, caller: str, args: Any) -> Tuple[Optional[str], Result]:
        """The course a teacher route acts on, or the refusal to answer."""
        if not isinstance(args, dict):
            return None, _bad("Request body must be a JSON object")
        room_id = valid_room_id(args.get("room_id"))
        if room_id is None:
            return None, _bad("'room_id' must be a valid Matrix room ID")
        if not await self._admins.is_course_admin(room_id, caller):
            return None, (403, FORBIDDEN)
        return room_id, (200, {})

    async def _views(self, room_id: str, rows: List[Dict[str, Any]]) -> List[Dict]:
        approvals = await self._approvals.for_room(room_id)
        return [
            invitation_view(
                row,
                len(approvals.pending.get(row["id"], [])),
                approvals.same_student_as.get(row["id"]),
            )
            for row in rows
        ]

    async def _view(self, room_id: str, row: Dict[str, Any]) -> Dict[str, Any]:
        return (await self._views(room_id, [row]))[0]

    # --- teacher routes ---

    async def add(self, caller: str, body: Any) -> Result:
        room_id, refusal = await self._admin_room(caller, body)
        if room_id is None:
            return refusal
        emails = body.get("emails")
        if not isinstance(emails, list) or not 1 <= len(emails) <= MAX_ADD:
            return _bad(f"'emails' must be a list of 1 to {MAX_ADD} addresses")
        source = body.get("source")
        if source not in SOURCES_ADDED:
            return _bad("'source' must be 'manual' or 'csv'")
        parsed = [parse_email(e) for e in emails]
        invalid = [i for i, p in enumerate(parsed) if p is None]
        if invalid:
            return _bad("Some addresses are not valid emails", invalid_indexes=invalid)
        entries = [p for p in parsed if p is not None]
        rows = await self._store.add(
            room_id, entries, source, caller, now_ms(), self._new_id
        )
        logger.info(
            "student invitations added: room=%s count=%d",
            room_id,
            len(entries),
        )
        return 200, {"invitations": await self._views(room_id, rows)}

    async def send(self, caller: str, body: Any) -> Result:
        room_id, refusal = await self._admin_room(caller, body)
        if room_id is None:
            return refusal
        parsed, invalid = _send_items(body.get("items"))
        if invalid is not None:
            return invalid
        # ``early`` sends a row waiting for its time now; without it a waiting
        # row is left alone.
        early = body.get("early", False)
        if not isinstance(early, bool):
            return _bad("'early' must be a boolean")
        code = await self._rooms.access_code(room_id)
        if not code:
            return NO_CLASS_CODE
        results: List[Dict[str, Any]] = []
        stopped: Optional[str] = None
        for ident, expected in parsed:
            status, before = await self._store.reserve_send(
                room_id, ident, expected, now_ms(), early=early
            )
            if status != "reserved" or before is None:
                results.append(
                    {"invitation_id": ident, "outcome": "skipped", "reason": status}
                )
                continue
            try:
                await self._mailer.send_invite(before, code)
            except Exception as error:
                reason = send_failure(error)
                # A row sent early goes back to its time only when no email can
                # have reached the student: the loop would send it unasked.
                await self._store.release_send(
                    before, keep_schedule=not_delivered(error)
                )
                logger.warning(
                    "student invitation %s not sent: %s (%s)",
                    log_id(ident),
                    reason,
                    type(error).__name__,
                )
                results.append(
                    {"invitation_id": ident, "outcome": "failed", "reason": reason}
                )
                if not recipient_refused(error):
                    # Ours to fix, so reported. Only an address the mail server
                    # refused at RCPT is the teacher's to correct; a message or
                    # sender refused with a 5xx is classed ``address_rejected``
                    # above but fails every send the same way.
                    capture_throttled(
                        "student_invitation_send_failed",
                        "student invitation email send failed",
                        level="error",
                        every_seconds=FAILURE_REPORT_EVERY_SECONDS,
                        tags={"error_type": type(error).__name__},
                    )
                if reason == "mail_error":
                    # The mail service itself failed: the rest would fail the
                    # same way, so stop and let the teacher retry them.
                    stopped = reason
                    break
                continue
            try:
                await self._store.record_sent(before, caller, now_ms())
            except Exception as error:
                # The email went out and its count stands; only the ledger
                # row is missing. Reported (ids only), not turned into an error.
                report_failure("invite sent event", error, invitation=ident)
            results.append({"invitation_id": ident, "outcome": "sent", "reason": None})
        logger.info(
            "student invitations send: room=%s sent=%d of %d",
            room_id,
            sum(1 for r in results if r["outcome"] == "sent"),
            len(parsed),
        )
        return 200, {"results": results, "stopped_reason": stopped}

    async def schedule(self, caller: str, body: Any) -> Result:
        """Set a later time for these emails; ``scheduled_send`` sends them
        then, re-reading the row, without the teacher's token. A course with
        no class code is refused now rather than failing on the day."""
        room_id, refusal = await self._admin_room(caller, body)
        if room_id is None:
            return refusal
        send_at = _future_ms(body.get("send_at_ms"), now_ms())
        if send_at is None:
            return 400, {
                "error": "'send_at_ms' must be a future time within 366 days",
                "errcode": "ORG.PANGEA.INVALID_SEND_AT",
            }
        parsed, invalid = _send_items(body.get("items"))
        if invalid is not None:
            return invalid
        if not await self._rooms.access_code(room_id):
            return NO_CLASS_CODE
        results: List[Dict[str, Any]] = []
        for ident, expected in parsed:
            status, _ = await self._store.schedule_send(
                room_id, ident, expected, send_at, caller, now_ms()
            )
            scheduled = status == "scheduled"
            results.append(
                {
                    "invitation_id": ident,
                    "outcome": "scheduled" if scheduled else "skipped",
                    "reason": None if scheduled else status,
                }
            )
        logger.info(
            "student invitations schedule: room=%s scheduled=%d of %d",
            room_id,
            sum(1 for r in results if r["outcome"] == "scheduled"),
            len(parsed),
        )
        return 200, {"results": results, "stopped_reason": None}

    async def list(self, caller: str, query: Any) -> Result:
        room_id, refusal = await self._admin_room(caller, query)
        if room_id is None:
            return refusal
        rows = await self._store.list_room(room_id)
        return 200, {"invitations": await self._views(room_id, rows)}

    async def revoke(self, caller: str, body: Any) -> Result:
        room_id, refusal = await self._admin_room(caller, body)
        if room_id is None:
            return refusal
        ident = _string(body.get("invitation_id"))
        if ident is None:
            return _bad("'invitation_id' is required")
        row = await self._store.revoke(room_id, ident, caller, now_ms())
        if row is None:
            return 404, NOT_FOUND
        logger.info("student invitation %s revoked", log_id(ident))
        return 200, {"invitation": await self._view(room_id, row)}

    async def pending_approvals(self, caller: str, query: Any) -> Result:
        room_id, refusal = await self._admin_room(caller, query)
        if room_id is None:
            return refusal
        return 200, {"pending": await self._approvals.pending_rows(room_id)}

    async def decide(self, caller: str, body: Any) -> Result:
        room_id, refusal = await self._admin_room(caller, body)
        if room_id is None:
            return refusal
        ident = _string(body.get("invitation_id"))
        user_id = _string(body.get("user_id"))
        decision = body.get("decision")
        if ident is None or user_id is None or decision not in ("grant", "deny"):
            return _bad("'invitation_id', 'user_id' and 'decision' are required")
        row = await self._store.in_room(room_id, ident)
        if row is None or await self._store.get_request(ident, user_id) is None:
            return 404, NOT_FOUND
        if decision == "deny":
            status, denied = await self._store.deny(ident, user_id, caller, now_ms())
            if status == "no_request" or denied is None:
                return 404, NOT_FOUND
            if status == "not_live":
                return _conflict(*_NOT_LIVE)
            logger.info("student invitation %s: approval denied", log_id(ident))
            return 200, {"invitation": await self._view(room_id, denied)}
        outcome, claimed = await self._approvals.grant(ident, user_id, caller)
        if outcome == CLAIMED and claimed is not None:
            logger.info("student invitation %s: approval granted", log_id(ident))
            return 200, {"invitation": await self._view(room_id, claimed)}
        if outcome == ALREADY_CLAIMED_IN_COURSE:
            return _conflict(*_ALREADY)
        if outcome == NOT_LIVE:
            return _conflict(*_NOT_LIVE)
        # The request went away since the read above (a re-invite).
        return 404, NOT_FOUND

    async def approve_all(self, caller: str, body: Any) -> Result:
        room_id, refusal = await self._admin_room(caller, body)
        if room_id is None:
            return refusal
        result = await self._approvals.approve_all(room_id, caller)
        logger.info(
            "student invitations approve_all: room=%s granted=%d"
            " skipped=%d refused=%d",
            room_id,
            len(result["granted"]),
            len(result["skipped_multiple"]),
            len(result["refused"]),
        )
        return 200, result

    async def invite_member(self, caller: str, body: Any) -> Result:
        room_id, refusal = await self._admin_room(caller, body)
        if room_id is None:
            return refusal
        user_id = _string(body.get("user_id"))
        if user_id is None:
            return _bad("'user_id' is required")
        if await self._rooms.membership(room_id, user_id) != "join":
            return _conflict("ORG.PANGEA.NOT_MEMBER", "User is not a course member")
        held = await self._store.joined_in_course(room_id, user_id)
        if held is not None:
            return 200, {"invitation_id": held["id"], "state": held["state"]}
        address = await self._accounts.first_email(user_id)
        key = email_key(address) if address is not None else None
        if key is None:
            return _conflict("ORG.PANGEA.NO_EMAIL", "User has no email")
        (row,) = await self._store.add(
            room_id,
            [(None, key)],
            SOURCE_MEMBER,
            caller,
            now_ms(),
            self._new_id,
            member_user_id=user_id,
        )
        logger.info(
            "student invitation %s created for a course member", log_id(row["id"])
        )
        return 200, {"invitation_id": row["id"], "state": row["state"]}

    async def live(self, caller: str, query: Any) -> Result:
        room_id, refusal = await self._admin_room(caller, query)
        if room_id is None:
            return refusal
        ident = _string(query.get("invitation_id"))
        if ident is None:
            return _bad("'invitation_id' is required")
        row = await self._store.in_room(room_id, ident)
        if row is None:
            return 200, {"live": False, "state": None}
        return 200, {"live": row["state"] in LIVE_STATES, "state": row["state"]}

    async def events(self, caller: str, query: Any) -> Result:
        """T12: this course's activity, newest first, one page at a time."""
        room_id, refusal = await self._admin_room(caller, query)
        if room_id is None:
            return refusal
        bounds: Dict[str, Optional[int]] = {}
        for name in ("from", "to"):
            raw = query.get(name)
            if raw is None:
                bounds[name] = None
            elif isinstance(raw, str) and raw.isdigit() and len(raw) <= 15:
                bounds[name] = int(raw)
            else:
                return _bad(f"'{name}' must be milliseconds since the epoch")
        action = query.get("action")
        if action is not None and action not in ACTIONS:
            return _bad("'action' is not a known event action")
        cursor = query.get("cursor")
        before = None
        if cursor is not None:
            before = _parse_cursor(cursor)
            if before is None:
                return _bad("'cursor' is not valid")
        events, after = await self._store.events(
            room_id,
            from_ms=bounds["from"],
            to_ms=bounds["to"],
            action=action,
            before=before,
        )
        return 200, {
            "events": events,
            "next_cursor": f"{after[0]}.{after[1]}" if after is not None else None,
        }

    async def managed_events(self, caller: str, query: Any) -> Result:
        """This course's managed-account activity (#799), newest first, one
        page at a time, read as T12 is."""
        room_id, refusal = await self._admin_room(caller, query)
        if room_id is None:
            return refusal
        page, bad = _page_query(query)
        if page is None:
            return bad
        events, after = await self._store.managed_events(
            room_id, from_ms=page.from_ms, to_ms=page.to_ms, before=page.before
        )
        return 200, _page_body(events, after)

    # --- student routes ---

    async def open(
        self, caller: str, invitation_id: str, consent: bool = False
    ) -> Result:
        """S1, a signed-in student opening their invitation link: claimed at
        once if the account has the invited address verified; otherwise a
        request for the teacher, answered ``pending`` (or ``denied``). An
        account older than an invitation to a Protected course is answered
        ``needs_consent`` until it opens with ``consent`` (#799). Idempotent."""
        ident = _string(invitation_id)
        row = await self._store.get(ident) if ident is not None else None
        if row is None or not (
            row["state"] == STATE_INVITED
            or (row["state"] == STATE_JOINED and row["claimant"] == caller)
        ):
            return 404, NOT_FOUND
        room_id = row["course_room_id"]
        answer = {"invitation_id": row["id"], "room_id": room_id}
        if row["state"] == STATE_JOINED:
            return 200, {"result": "claimed", **answer}
        if not consent and await self._claims.needs_consent(row, caller):
            return 200, {"result": NEEDS_CONSENT, **answer}
        if row["email_key"] not in await self._accounts.verified_email_keys(caller):
            # Another address records a request for the teacher: a request
            # never stands in for a claim.
            status, request = await self._store.record_request(
                row["id"], caller, now_ms(), consent=consent
            )
            if status == "already_in_course":
                # Identity is the account and its verified address, never the
                # link it opened (owner rule 2026-10-11): nothing written.
                return _conflict(*_ALREADY)
            if status == "not_live" or request is None:
                return 404, NOT_FOUND
            if request["decision"] == DECISION_DENIED:
                return 200, {"result": "denied", **answer}
            logger.info("student invitation %s requested", log_id(row["id"]))
            return 200, {"result": "pending", **answer}
        outcome, _ = await self._claims.claim(row["id"], caller, consent=consent)
        if outcome == CLAIMED:
            return 200, {"result": "claimed", **answer}
        if outcome == ALREADY_CLAIMED_IN_COURSE:
            return _conflict(*_ALREADY)
        if outcome == NOT_LIVE:
            return 404, NOT_FOUND
        return 200, {"result": "pending", **answer}

    async def mine_joined(self, caller: str) -> Result:
        rows = await self._store.joined_by(caller)
        return 200, {
            "invitations": [
                {
                    "invitation_id": r["id"],
                    "room_id": r["course_room_id"],
                    "invited_by": r["invited_by"],
                }
                for r in rows
            ]
        }

    # --- public routes ---

    async def hint(self, query: Any) -> Result:
        ident = plausible_id(
            query.get("invitation_id") if isinstance(query, dict) else None
        )
        row = await self._store.get(ident) if ident is not None else None
        if row is None or not hintable(row):
            return 404, NOT_FOUND
        return 200, {
            "course_name": await self._rooms.course_name(row["course_room_id"]),
            "invited_email": row["email_key"],
            "masked_email_hint": mask_email(row["email_key"]),
        }


# --- HTTP ---

Handler = Callable[..., Awaitable[Result]]


async def guarded(name: str, call: Callable[[], Awaitable[Result]]) -> Result:
    """Run a route; an unexpected failure is a 500 reported with ids only."""
    try:
        return await call()
    except Exception as error:
        if isinstance(error, ClaimJoinFailed):
            if error.control is not None:
                # silent-ok: a Protected course refused the join, answered 403 naming the control
                logger.info("%s: refused by the control %s", name, error.control)
                return 403, refusal_body(error.control, error.by)
            logger.warning("%s: the account could not join the course", name)
        report_failure(name, error)
        return 500, INTERNAL


def read_json(request: SynapseRequest) -> Any:
    """The body as JSON, or None. Never logs it: it carries addresses."""
    try:
        raw = request.content.read(_MAX_BODY_BYTES + 1)
        if len(raw) > _MAX_BODY_BYTES:
            return None
        return json.loads(raw.decode("utf-8"))
    # silent-ok: an unreadable body is answered 400, and must not reach a log
    except Exception:
        return None


def _read_query(request: SynapseRequest) -> Dict[str, Any]:
    query: Dict[str, Any] = {}
    args: Dict[bytes, List[bytes]] = dict(request.args or {})
    for key, values in args.items():
        if len(values) != 1:
            continue
        try:
            query[key.decode("utf-8")] = values[0].decode("utf-8")
        # silent-ok: an undecodable parameter is treated as absent (400/404)
        except UnicodeDecodeError:
            continue
    return query


class StudentInvitationRoute(Resource):
    """One route: ``kind`` is "teacher" or "student" (token required) or
    "public" (limited per client IP)."""

    isLeaf = True

    def __init__(
        self,
        homeserver: Any,
        name: str,
        method: str,
        kind: str,
        handler: Handler,
        limiter: SlidingWindowRateLimiter,
    ) -> None:
        super().__init__()
        self._auth = homeserver.get_auth()
        self._name = name
        self._method = method
        self._kind = kind
        self._handler = handler
        self._limiter = limiter

    def render_GET(self, request: SynapseRequest) -> Any:
        return self._render(request, "GET")

    def render_POST(self, request: SynapseRequest) -> Any:
        return self._render(request, "POST")

    def _render(self, request: SynapseRequest, method: str) -> Any:
        if method != self._method:
            respond_with_json(
                request,
                405,
                {"error": "Method not allowed", "errcode": "M_UNRECOGNIZED"},
                send_cors=True,
            )
            return server.NOT_DONE_YET
        run_in_background(self._async_render, request)
        return server.NOT_DONE_YET

    async def _async_render(self, request: SynapseRequest) -> None:
        status, payload = await guarded(self._name, lambda: self._dispatch(request))
        respond_with_json(request, status, payload, send_cors=True)

    async def _dispatch(self, request: SynapseRequest) -> Result:
        if self._kind == "public":
            if self._limiter.is_rate_limited(request.getClientAddress().host):
                return 429, RATE_LIMITED
            return await self._handler(self._args(request))
        caller = await self._caller(request)
        if not isinstance(caller, str):
            return caller
        if self._kind == "student" and self._method == "GET":
            return await self._handler(caller)
        return await self._handler(caller, self._args(request))

    def _args(self, request: SynapseRequest) -> Any:
        return read_json(request) if self._method == "POST" else _read_query(request)

    async def _caller(self, request: SynapseRequest) -> Union[str, Result]:
        """The signed-in caller, or the 401 or 429 to answer."""
        requester = await self._requester(request)
        if isinstance(requester, tuple):
            return requester
        return requester.user.to_string()

    async def _requester(self, request: SynapseRequest) -> Union[Requester, Result]:
        """The signed-in requester, or the 401 or 429 to answer."""
        try:
            requester = await self._auth.get_user_by_req(request)
        # silent-ok: the caller's own auth failure, answered 401
        except (
            MissingClientTokenError,
            InvalidClientTokenError,
            InvalidClientCredentialsError,
            AuthError,
        ):
            return 401, UNAUTHORIZED
        if self._limiter.is_rate_limited(requester.user.to_string()):
            return 429, RATE_LIMITED
        return requester


class InvitationOpenRoute(StudentInvitationRoute):
    """S1, ``POST …/student_invitations/{invitation_id}/open`` with ``{}``.
    Twisted has moved the id segment to ``prepath`` when this leaf is reached
    through ``StudentInvitationsRoot``; ``postpath`` must be exactly
    ``open``."""

    async def _dispatch(self, request: SynapseRequest) -> Result:
        if [segment for segment in request.postpath or [] if segment] != [b"open"]:
            return 404, NOT_FOUND
        try:
            ident = (request.prepath or [])[-1].decode("utf-8")
        # silent-ok: an undecodable id is no invitation, answered 404
        except (IndexError, UnicodeDecodeError):
            return 404, NOT_FOUND
        caller = await self._caller(request)
        if not isinstance(caller, str):
            return caller
        body = read_json(request)
        if body not in ({}, {"consent": True}):
            return _bad('The request body must be {} or {"consent": true}')
        return await self._handler(caller, ident, consent=bool(body))


class StudentInvitationsRoot(Resource):
    """``…/student_invitations``: its fixed routes (``add``, ``list``, …)
    are its children; any other segment is an invitation id, served by the
    open route. The path itself belongs to ``base`` when given: the course
    invite code feature's own read (email_invite.student_invitation_api,
    ``GET …/student_invitations?room_id=``), which shares this path. One
    resource may sit at a path, so this one hands that request to it
    unchanged."""

    def __init__(
        self, open_route: InvitationOpenRoute, base: Optional[Resource] = None
    ) -> None:
        super().__init__()
        self._open = open_route
        self._base = base

    def getChild(self, path: bytes, request: Any) -> Resource:
        if path == b"" and self._base is not None:
            return self._base
        return self._open

    def render(self, request: SynapseRequest) -> Any:
        if self._base is not None:
            return self._base.render(request)
        respond_with_json(request, 404, NOT_FOUND, send_cors=True)
        return server.NOT_DONE_YET
