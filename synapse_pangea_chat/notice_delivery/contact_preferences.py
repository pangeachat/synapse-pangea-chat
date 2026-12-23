"""A signed-in person reads, and lifts, what they refused as a contact.

``/_synapse/client/pangea/v1/contact_preferences`` with the caller's own
Matrix token:

- ``GET`` answers ``{"refused": [...], "all_off", "suppressed", "disabled"}``:
  the kinds of mail a CMS contact holding an address confirmed on the account
  has refused, whether that contact refused all mail, and the two stops only
  the team lifts (a bounce or complaint, and a disabled contact).
- ``POST`` with ``{"category": "<kind>"}`` or ``{"all_off": true}`` removes
  that one refusal and answers the same shape, with ``cleared``.

The account's own switches are ``pangea.communication_preferences``, which the
app reads and writes itself; this is the other record, which only the CMS
holds (contact_refusal.py). The app shows a kind as off when either refuses
it, and turning it back on clears both.

The addresses are the account's confirmed ones, read here, and the request
carries none, so a person reads and lifts only their own refusals. Nothing
here adds a refusal or lifts a suppression. When the CMS cannot be asked the
answer is 502, never an empty state: the app must not show mail as on when it
could not find out.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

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
from twisted.web.resource import Resource

from synapse_pangea_chat.notice_delivery.categories import (
    MISSED_MESSAGE_CATEGORY,
    REFUSABLE_CATEGORIES,
)
from synapse_pangea_chat.notice_delivery.contact_refusal import (
    ContactRefusals,
    ContactRefusalUnavailable,
)
from synapse_pangea_chat.notice_delivery.rate_limit import SlidingWindowRateLimiter
from synapse_pangea_chat.room_code.extract_body_json import extract_body_json
from synapse_pangea_chat.sentry_capture import capture_message

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.notice_delivery.contact_preferences"
)

# A contact never holds the missed-message switch: that mail goes to an
# account, and the account's own store is where it is refused.
CONTACT_CATEGORIES = REFUSABLE_CATEGORIES - {MISSED_MESSAGE_CATEGORY}

# A settings screen reads once and clears a switch at a time.
REQUESTS_PER_BURST = 30
BURST_DURATION_SECONDS = 60

_BAD_BODY = {
    "error": 'Body must be {"category": "<kind>"} or {"all_off": true}',
    "errcode": "M_BAD_JSON",
}


def _report(reason: str, cause: str) -> None:
    """One Sentry event with fixed text. Never ``capture_exception`` or an
    ERROR log here: either ships each frame's local variables, and these
    frames hold the account's addresses and the CMS key's header."""
    capture_message(
        "contact preferences request failed",
        level="error",
        tags={"reason": reason},
        context={"cause": cause},
        without_breadcrumbs=True,
    )


def parse_clear(body: Any) -> Optional[Tuple[Optional[str], bool]]:
    """The one refusal a POST names, as (category, all_off), or None for a
    body that names none, both, or a kind a contact cannot refuse."""
    if not isinstance(body, dict):
        return None
    category = body.get("category")
    all_off = body.get("all_off")
    if all_off is True and category is None:
        return None, True
    if all_off is None and isinstance(category, str) and category in CONTACT_CATEGORIES:
        return category, False
    return None


class ContactPreferences(Resource):
    isLeaf = True

    def __init__(self, api: ModuleApi, config: PangeaChatConfig):
        super().__init__()
        self._auth = api._hs.get_auth()
        self._contact_refusals = ContactRefusals(api, config)
        self._rate_limiter = SlidingWindowRateLimiter(
            requests_per_burst=REQUESTS_PER_BURST,
            burst_duration_seconds=BURST_DURATION_SECONDS,
        )

    def render_GET(self, request: SynapseRequest):
        run_in_background(self._respond, request, clearing=False)
        return server.NOT_DONE_YET

    def render_POST(self, request: SynapseRequest):
        run_in_background(self._respond, request, clearing=True)
        return server.NOT_DONE_YET

    async def _respond(self, request: SynapseRequest, *, clearing: bool) -> None:
        try:
            requester = await self._auth.get_user_by_req(request)
            user_id = requester.user.to_string()

            if self._rate_limiter.is_rate_limited(user_id):
                respond_with_json(
                    request,
                    429,
                    {"error": "Rate limited", "errcode": "M_LIMIT_EXCEEDED"},
                    send_cors=True,
                )
                return

            if not clearing:
                state = await self._contact_refusals.state(user_id)
                respond_with_json(request, 200, state.to_json(), send_cors=True)
                return

            named = parse_clear(await extract_body_json(request))
            if named is None:
                respond_with_json(request, 400, _BAD_BODY, send_cors=True)
                return
            category, all_off = named
            after, cleared = await self._contact_refusals.clear(
                user_id, category=category, all_off=all_off
            )
            if cleared:
                # Who turned which kind back on, never an address. Deployed
                # servers log this module at WARNING, so the line shows only
                # where INFO is on; the CMS logs each clear by contact.
                logger.info(
                    "contact refusal cleared from the app: user=%s refusal=%s",
                    user_id,
                    "all_off" if all_off else category,
                )
            payload: Dict[str, Any] = {"cleared": cleared, **after.to_json()}
            respond_with_json(request, 200, payload, send_cors=True)

        # silent-ok: the caller's auth failure, answered 401 (logged at INFO)
        except (
            MissingClientTokenError,
            InvalidClientTokenError,
            InvalidClientCredentialsError,
            AuthError,
        ) as e:
            logger.info("Authentication failed: %s", e)
            respond_with_json(
                request,
                401,
                {"error": "Unauthorized", "errcode": "M_UNAUTHORIZED"},
                send_cors=True,
            )
        except ContactRefusalUnavailable as error:
            logger.warning("contact preferences unreadable: %s", error)
            _report("cms_unavailable", str(error))
            respond_with_json(
                request,
                502,
                {"error": "Contact preferences unavailable", "errcode": "M_UNKNOWN"},
                send_cors=True,
            )
        except Exception as error:  # noqa: BLE001
            # WARNING with the type only, then one explicit report: an ERROR
            # record or a traceback would carry this frame's addresses.
            logger.warning(
                "Error handling contact preferences: %s", type(error).__name__
            )
            _report("unexpected", type(error).__name__)
            respond_with_json(
                request, 500, {"error": "Internal server error"}, send_cors=True
            )
