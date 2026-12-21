"""``/_synapse/client/pangea/v2/course_teacher_invitations`` — a course admin
invites a fellow teacher into their course by email, from the dashboard's Add
teachers (knock-with-code.instructions.md, "Codes, share kit and existing
courses").

The invitation is an additional-instructor invitation like the operator's
(``instructor_invitations.py``): claimed by its link or by signing in with the
invited address verified, it makes the account a course admin and uses no
seat. Unlike the operator's, this module emails it, now or at a time the
teacher picks, as a student invitation is sent; the engagement runner leaves it
alone (its ``source`` reads ``dashboard``).

Routes, all with the teacher's own token, checked in order: token (401), rate
limit (429), input (400), course admin (403; one body, so no route is an oracle
for which rooms exist), then the route:

- ``POST …/course_teacher_invitations`` ``{room_id, email, send_at_ms?}``:
  invite. Without ``send_at_ms`` the email goes now; with it, at that time
  (within 366 days). An address already a course admin, or already invited and
  waiting, is refused (409).
- ``GET …/course_teacher_invitations?room_id=``: the course's waiting teacher
  invitations made here.
- ``POST …/course_teacher_invitations/withdraw`` ``{room_id, invitation_id}``.

Addresses travel only in request bodies and in answers to course admins;
nothing here logs an address, a code or a request body.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional, Tuple, cast
from uuid import uuid4

from synapse.api.errors import (
    AuthError,
    InvalidClientCredentialsError,
    InvalidClientTokenError,
    MissingClientTokenError,
)
from synapse.http import server
from synapse.http.server import respond_with_json
from synapse.logging.context import run_in_background
from synapse.metrics.background_process_metrics import run_as_background_process
from synapse.types import UserID
from synapse.util.async_helpers import Linearizer
from twisted.web.resource import Resource

from synapse_pangea_chat.email_invite.course_invitations import DASHBOARD_SOURCE
from synapse_pangea_chat.moderation.compat import (
    background_process_args,
    looping_call_interval,
)
from synapse_pangea_chat.notice_delivery.rate_limit import SlidingWindowRateLimiter
from synapse_pangea_chat.push_rules_writer import writes_push_rules
from synapse_pangea_chat.room_code.code_lookup import new_unique_code
from synapse_pangea_chat.student_invitations.api import (
    FORBIDDEN,
    INTERNAL,
    MAX_SEND_AHEAD_MS,
    NOT_FOUND,
    RATE_LIMITED,
    UNAUTHORIZED,
    parse_email,
    read_json,
    valid_room_id,
)
from synapse_pangea_chat.student_invitations.claim import now_ms
from synapse_pangea_chat.student_invitations.report import log_id, report_failure

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.email_invite.teacher_invitations"
)

PATH = "/_synapse/client/pangea/v2/course_teacher_invitations"
RATE_LIMIT_ROUTE = "course_teacher_invitations"
TICK_SECONDS = 60
#: Scheduled emails sent at most per tick, so a slow mail server holds no tick long.
BATCH = 20

ALREADY_ADMIN = "ORG.PANGEA.ALREADY_COURSE_ADMIN"
ALREADY_INVITED = "ORG.PANGEA.ALREADY_INVITED"

Result = Tuple[int, Dict[str, Any]]


def _bad(message: str) -> Result:
    return 400, {"error": message, "errcode": "M_INVALID_PARAM"}


def invitation_email(inviter: str, course: str) -> Dict[str, str]:
    """The invitation's words, around the claim link the mailer adds. Plain
    text: the mailer's template escapes it."""
    return {
        "subject": f"Join {course} as a teacher",
        "body": (
            f"{inviter} invited you to teach {course} with them on Pangea Chat.\n\n"
            "Open the link and sign up or sign in to join as a course admin. "
            "You can then manage the course and its students, as they can. "
            "Joining as a teacher does not use a seat."
        ),
        "cta_label": "Join as a teacher",
    }


class TeacherInvitations:
    """The routes' logic, apart from HTTP."""

    def __init__(
        self,
        api: Any,
        invitations: Any,
        claims: Any,
        sender: Any,
        admins: Any,
        rooms: Any,
        now: Callable[[], int] = now_ms,
    ) -> None:
        self._api = api
        self._invitations = invitations
        self._claims = claims
        # course_invitation_api.CourseInvitationAPI: its ``send`` checks the
        # address's refusals, records each attempt and never raises on mail.
        self._sender = sender
        self._admins = admins
        self._rooms = rooms
        self._now = now
        self._running = False
        # One course's invite, withdraw and scheduled send run one at a time:
        # a double submit cannot make two invitations (and two emails) for one
        # address, and a withdrawn invitation is never emailed after the
        # withdraw returns. A process-local lock suffices: workers serve only
        # the /_matrix endpoints routed to them, so this route is the main
        # process's, and the scheduled loop runs on the push-rules writer,
        # which is the main process too (no push_rules stream worker). The
        # discussion-room lock relies on the same.
        self._locks = Linearizer(
            name="pangea_teacher_invitations", clock=api._hs.get_clock()
        )

    async def _admin_room(self, caller: str, args: Any) -> Tuple[Optional[str], Result]:
        if not isinstance(args, dict):
            return None, _bad("Request body must be a JSON object")
        room_id = valid_room_id(args.get("room_id"))
        if room_id is None:
            return None, _bad("'room_id' must be a valid Matrix room ID")
        if not await self._admins.is_course_admin(room_id, caller):
            return None, (403, FORBIDDEN)
        return room_id, (200, {})

    async def invite(self, caller: str, body: Any) -> Result:
        room_id, refusal = await self._admin_room(caller, body)
        if room_id is None:
            return refusal
        parsed = parse_email(body.get("email"))
        if parsed is None:
            return _bad("'email' must be an email address")
        email = parsed[1]
        send_at = body.get("send_at_ms")
        if send_at is not None:
            now = self._now()
            if (
                isinstance(send_at, bool)
                or not isinstance(send_at, int)
                or not now < send_at <= now + MAX_SEND_AHEAD_MS
            ):
                return 400, {
                    "error": "'send_at_ms' must be a future time within 366 days",
                    "errcode": "ORG.PANGEA.INVALID_SEND_AT",
                }
        async with self._locks.queue(room_id):
            return await self._invite_locked(caller, room_id, email, send_at)

    async def _invite_locked(
        self, caller: str, room_id: str, email: str, send_at: Optional[int]
    ) -> Result:
        if await self._is_admin_address(room_id, email):
            return 409, {"error": "Already a course admin", "errcode": ALREADY_ADMIN}
        # Any open invitation for this course and address, the team's as well as
        # the dashboard's: a second would send the teacher a second link.
        if any(
            _canonical(address) == email
            for address in await self._invitations.open_instructor_addresses(room_id)
        ):
            return 409, {"error": "Already invited", "errcode": ALREADY_INVITED}
        state = await self._api.get_room_state(room_id)
        plan = state.get(("pangea.course_plan", ""))
        spec = {
            "kind": "instructor",
            "source": DASHBOARD_SOURCE,
            "title": await self._rooms.course_name(room_id) or "",
            "course_plan_id": _content_text(plan, "uuid"),
            "target_language": _content_text(plan, "l2"),
        }
        code = await new_unique_code(self._api._hs.get_datastores().main, self._claims)
        if code is None:
            return 503, {"error": "Unable to allocate a code"}
        created_at = self._now()
        # A fresh key per invitation: one withdrawn can be followed by another.
        ident, _ = await self._invitations.prepare(
            caller,
            f"{DASHBOARD_SOURCE}:{uuid4().hex}",
            spec,
            email,
            code,
            created_at,
            room_id=room_id,
            send_at_ms=send_at,
        )
        if send_at is None:
            await self._send(ident, room_id, caller, email)
        logger.info(
            "teacher invitation %s made: room=%s scheduled=%s",
            log_id(ident),
            room_id,
            send_at is not None,
        )
        # Built from what this call wrote, not read back from the waiting
        # list: a teacher who claims the moment the email lands has left it.
        row = {
            "invitation_id": ident,
            "email": email,
            "invited_by": caller,
            "created_at_ms": created_at,
            "send_at_ms": send_at,
        }
        return 200, await self._row_view(row)

    async def list(self, caller: str, query: Any) -> Result:
        room_id, refusal = await self._admin_room(caller, query)
        if room_id is None:
            return refusal
        rows = await self._invitations.teacher_invitations(room_id)
        return 200, {"invitations": [await self._row_view(row) for row in rows]}

    async def withdraw(self, caller: str, body: Any) -> Result:
        room_id, refusal = await self._admin_room(caller, body)
        if room_id is None:
            return refusal
        ident = body.get("invitation_id")
        if not isinstance(ident, str) or not 0 < len(ident) <= 100:
            return _bad("'invitation_id' is required")
        async with self._locks.queue(room_id):
            revoked = await self._invitations.revoke_teacher_invitation(ident, room_id)
        if not revoked:
            return 404, NOT_FOUND
        logger.info("teacher invitation %s withdrawn: room=%s", log_id(ident), room_id)
        return 200, {"invitation_id": ident, "status": "revoked"}

    async def _row_view(self, row: Dict[str, Any]) -> Dict[str, Any]:
        status = await self._invitations.status(row["invitation_id"])
        outcome = status["delivery_outcome"]
        if row["send_at_ms"] is not None:
            state = "scheduled"
        elif outcome == "accepted":
            state = "sent"
        else:
            # Refused by the address's preferences, failed, or not known.
            state = "not_sent"
        # When the email last went out (the mail server took it), as the
        # dashboard shows a student invitation's "Sent …"; None until then.
        sent_at = max(
            (
                d["finished_at_ms"] or d["created_at_ms"]
                for d in status["deliveries"]
                if d["outcome"] == "accepted"
            ),
            default=None,
        )
        return {
            "invitation_id": row["invitation_id"],
            "email": row["email"],
            "invited_by": row["invited_by"],
            "created_at_ms": row["created_at_ms"],
            "send_at_ms": row["send_at_ms"],
            "sent_at_ms": sent_at,
            "state": state,
            "delivery_outcome": outcome,
        }

    async def _is_admin_address(self, room_id: str, email: str) -> bool:
        main = self._api._hs.get_datastores().main
        user_id = await main.get_user_id_by_threepid("email", email)
        return isinstance(user_id, str) and await self._admins.is_course_admin(
            room_id, user_id
        )

    async def _send(self, ident: str, room_id: str, inviter: str, email: str) -> None:
        code = await self._sender.link_code(ident)
        course = await self._rooms.course_name(room_id) or "your course"
        await self._sender.send(
            ident,
            code,
            email,
            rendered=invitation_email(await self._display_name(inviter), course),
        )

    async def _display_name(self, user_id: str) -> str:
        try:
            profile = await self._api.get_profile_for_user(
                UserID.from_string(user_id).localpart
            )
            name = getattr(profile, "display_name", None)
        # silent-ok: an unreadable profile is named by its account instead
        except Exception:
            name = None
        return name.strip() if isinstance(name, str) and name.strip() else "A teacher"

    # --- scheduled sends ---

    def start(self) -> None:
        # One process sends, as for scheduled student invitations.
        if not writes_push_rules(self._api):
            return
        homeserver = self._api._hs
        homeserver.get_clock().looping_call(
            cast(Any, run_as_background_process),
            cast(Any, looping_call_interval(TICK_SECONDS)),
            *background_process_args(
                homeserver, "pangea_scheduled_teacher_invites", self.run_due
            ),
        )

    async def run_due(self) -> None:
        if self._running:
            return
        self._running = True
        try:
            for _ in range(BATCH):
                ident = await self._invitations.take_due_teacher_invitation(self._now())
                if ident is None:
                    return
                await self._send_taken(ident)
        except Exception as error:
            report_failure("scheduled teacher invitations tick", error)
        finally:
            self._running = False

    async def _send_taken(self, ident: str) -> None:
        """Email one invitation taken from the due set. It was taken out first,
        so a failure loses this email rather than sending two: the teacher sees
        it as not sent and can withdraw it and invite again."""
        try:
            row = await self._invitations.get(ident)
            if row is None:
                return
            async with self._locks.queue(row["room_id"]):
                # Read again under the lock: a withdraw that returned first wins.
                row = await self._invitations.get(ident)
                if row is None or row["status"] != "prepared":
                    return
                await self._send(
                    ident,
                    row["room_id"],
                    await self._invitations.operator_of(ident),
                    row["requested_email"],
                )
        except Exception as error:
            report_failure("scheduled teacher invitation", error, invitation=ident)


def _content_text(event: Any, key: str) -> str:
    value = event.content.get(key) if event is not None else None
    return value if isinstance(value, str) else ""


def _query(request: Any) -> Dict[str, str]:
    query: Dict[str, str] = {}
    args: Dict[bytes, List[bytes]] = dict(request.args or {})
    for key, values in args.items():
        if len(values) != 1:
            continue
        try:
            query[key.decode("utf-8")] = values[0].decode("utf-8")
        # silent-ok: an undecodable parameter is treated as absent (400)
        except UnicodeDecodeError:
            continue
    return query


class TeacherInvitationsResource(Resource):
    isLeaf = True

    def __init__(
        self, api: Any, logic: TeacherInvitations, limiter: SlidingWindowRateLimiter
    ) -> None:
        super().__init__()
        self._auth = api._hs.get_auth()
        self._logic = logic
        self._limiter = limiter

    def render_GET(self, request: Any) -> Any:
        run_in_background(self._render, request, "GET")
        return server.NOT_DONE_YET

    def render_POST(self, request: Any) -> Any:
        run_in_background(self._render, request, "POST")
        return server.NOT_DONE_YET

    async def _render(self, request: Any, method: str) -> None:
        try:
            status, body = await self._dispatch(request, method)
        except Exception as error:
            report_failure("teacher invitations", error)
            status, body = 500, INTERNAL
        respond_with_json(request, status, body, send_cors=True)

    async def _dispatch(self, request: Any, method: str) -> Result:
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
        caller = requester.user.to_string()
        if self._limiter.is_rate_limited(caller):
            return 429, RATE_LIMITED
        subpath = [part for part in (request.postpath or []) if part]
        if subpath == [b"withdraw"] and method == "POST":
            return await self._logic.withdraw(caller, read_json(request))
        if subpath:
            return 404, NOT_FOUND
        if method == "GET":
            return await self._logic.list(caller, _query(request))
        return await self._logic.invite(caller, read_json(request))


def _canonical(address: str) -> str:
    """A stored address as ``parse_email`` keys one. The team's invitations
    store the address as entered; one that no longer parses compares as
    lower-case."""
    parsed = parse_email(address)
    return parsed[1] if parsed else address.strip().lower()
