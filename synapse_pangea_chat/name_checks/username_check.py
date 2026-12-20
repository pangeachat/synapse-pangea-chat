"""The Google sign-up username page's live name check.

GET /_synapse/client/pangea/v1/username_check?username=<localpart>

Synapse's username page checks only whether a username is taken
(`/_synapse/client/pick_username/check`), and the module's name check runs
only when the account is created, where Synapse answers a refusal with a
vague error. This lets the page (synapse-templates'
`sso_auth_account_details.js`) show a refused username as the person types.

- Only for a browser in the middle of an SSO sign-up: the request must carry
  Synapse's `username_mapping_session` cookie for a live session, as
  Synapse's own check requires, so the endpoint cannot be used to probe the
  word lists from outside a sign-up.
- Rate-limited per sign-up session, not per IP: a class signing up together
  shares one school IP.
- Answers `{"allowed": bool}` only: never which check or word refused it.
- Refuses a username Synapse could never register (invalid characters,
  too long) with 400 before any check runs, so only a real candidate reaches
  the paid checks.
- Uses `username_refused`, as the sign-up spam check and the email sign-up
  endpoint do, so the page and the server always agree. A failed check
  allows the username, as there (the page then submits and the spam check
  decides).
- The module never logs the username. (Synapse's access log records the
  request URI, and Synapse logs an unknown session's id, as it does for its
  own availability check.)

No cap across sessions: each needs a Google sign-in and lasts about 15
minutes, and submitting the page already gives the same yes or no. If the
choreographer's spend on this endpoint ever shows in its costs, add a per-IP
ceiling here.
"""

from __future__ import annotations

import logging
import time
from typing import Dict, List

from synapse.api.constants import MAX_USERID_LENGTH
from synapse.api.errors import Codes, SynapseError
from synapse.handlers.sso import USERNAME_MAPPING_SESSION_COOKIE_NAME
from synapse.http import server
from synapse.http.server import respond_with_json
from synapse.http.servlet import parse_string
from synapse.http.site import SynapseRequest
from synapse.logging.context import run_in_background
from synapse.module_api import ModuleApi
from synapse.types import UserID, contains_invalid_mxid_characters
from twisted.web.resource import Resource

from synapse_pangea_chat.moderation.compat import reraise_if_cancelled
from synapse_pangea_chat.moderation.log_safety import error_site, report_failure
from synapse_pangea_chat.name_checks.hook import NameChecker
from synapse_pangea_chat.name_checks.signup import username_refused

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.name_checks.username_check"
)

PATH = "/_synapse/client/pangea/v1/username_check"

#: Checks one sign-up session may ask for per window. The page asks once per
#: pause in typing, after the username passes the "taken" check.
CHECKS_PER_WINDOW = 30
WINDOW_SECONDS = 60.0


class SessionRateLimiter:
    """At most `limit` calls per session per `window` seconds. Sessions live
    about 15 minutes in Synapse; quiet ones are swept once per window."""

    def __init__(self, limit: int = CHECKS_PER_WINDOW, window: float = WINDOW_SECONDS):
        self._limit = limit
        self._window = window
        self._log: Dict[str, List[float]] = {}
        self._last_sweep = 0.0

    def limited(self, session_id: str, now: float) -> bool:
        if now - self._last_sweep >= self._window:
            self._last_sweep = now
            for key, stamps in list(self._log.items()):
                if all(now - t > self._window for t in stamps):
                    del self._log[key]
        stamps = [t for t in self._log.get(session_id, []) if now - t <= self._window]
        self._log[session_id] = stamps
        if len(stamps) >= self._limit:
            return True
        stamps.append(now)
        return False


class UsernameCheck(Resource):
    isLeaf = True

    def __init__(self, api: ModuleApi, checker: NameChecker) -> None:
        super().__init__()
        self._checker = checker
        self._sso_handler = api._hs.get_sso_handler()
        self._server_name = api.server_name
        self._limiter = SessionRateLimiter()

    def render_GET(self, request: SynapseRequest):
        run_in_background(self._async_render_GET, request)
        return server.NOT_DONE_YET

    async def _async_render_GET(self, request: SynapseRequest) -> None:
        try:
            await self._answer(request)
        # silent-ok: answered 500 and reported to Sentry by type and site only
        except Exception as exc:
            reraise_if_cancelled(exc)
            # No request data in the log: the username must not be logged.
            logger.warning(
                "username check failed at %s (%s)", error_site(exc), type(exc).__name__
            )
            report_failure(
                "name_check_username_page_failed",
                "Name check: the username page's check failed; the page allows "
                "the name and the server checks it on submit",
                exc,
            )
            respond_with_json(
                request,
                500,
                {"errcode": "M_UNKNOWN", "error": "Internal server error"},
                send_cors=True,
            )

    async def _answer(self, request: SynapseRequest) -> None:
        try:
            username = parse_string(request, "username", required=True)
            cookie = request.getCookie(USERNAME_MAPPING_SESSION_COOKIE_NAME)
            if not cookie:
                raise SynapseError(400, "missing session_id")
            session_id = cookie.decode("ascii", errors="replace")
            # Raises 400 "unknown session" for a missing or expired session.
            self._sso_handler.get_mapping_session(session_id)
            self._check_localpart(username)
        # silent-ok: the caller's error, answered with its own status
        except SynapseError as e:
            respond_with_json(request, e.code, e.error_dict(None), send_cors=True)
            return
        if self._limiter.limited(session_id, time.monotonic()):
            respond_with_json(
                request,
                429,
                {"errcode": "M_LIMIT_EXCEEDED", "error": "Rate limited"},
                send_cors=True,
            )
            return
        # username_refused reports its own failures and allows on one.
        refused = await username_refused(self._checker, username)
        respond_with_json(request, 200, {"allowed": not refused}, send_cors=True)

    def _check_localpart(self, localpart: str) -> None:
        """Synapse's cheap username rules (`RegistrationHandler.check_username`),
        so a name it could never register costs no check."""
        if not localpart or contains_invalid_mxid_characters(localpart):
            raise SynapseError(400, "Invalid username", Codes.INVALID_USERNAME)
        if len(UserID(localpart, self._server_name).to_string()) > MAX_USERID_LENGTH:
            raise SynapseError(400, "Username too long", Codes.INVALID_USERNAME)
