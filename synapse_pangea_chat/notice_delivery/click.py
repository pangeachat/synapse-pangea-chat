"""``GET /_synapse/client/pangea/v1/n?t=…`` — the notice email's click-through.

Records the open as the same first-party ``p.room.notice.opened`` event the
client writes on a push tap — so an email click feeds cooldown and backoff
exactly like a tap does — then redirects to the app. Recording never blocks the
redirect: a person who clicked gets where they were going even if the record
fails, and the failure is logged.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Dict, Optional

from synapse.api.errors import SynapseError
from synapse.http import server
from synapse.http.server import respond_with_redirect
from synapse.http.site import SynapseRequest
from synapse.logging.context import run_in_background
from synapse.module_api import ModuleApi
from twisted.web.resource import Resource

from synapse_pangea_chat.notice_delivery.common import (
    CLICK_ORIGIN_CLAIM_MAIL,
    LINK_NAMES,
    TOKEN_KIND_CLICK,
    app_url,
    destination_url,
    now_ms,
    token_destination,
    token_secret,
)
from synapse_pangea_chat.notice_delivery.rate_limit import SlidingWindowRateLimiter
from synapse_pangea_chat.notice_delivery.tokens import verify_token
from synapse_pangea_chat.sentry_capture import capture_throttled

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

logger = logging.getLogger("synapse.module.synapse_pangea_chat.notice_delivery.click")

BOT_NOTICE_OPENED_EVENT_TYPE = "p.room.notice.opened"

# The room refusing the write: the person left their bot DM, or it is gone.
# Expected for a link that lives 90 days, so it is not reported.
_ROOM_REFUSAL_CODES = (403, 404)


def _first_arg(request: SynapseRequest, key: bytes) -> Optional[str]:
    args: Dict[bytes, list] = dict(request.args or {})
    values = args.get(key) or []
    if not values:
        return None
    try:
        return values[0].decode("utf-8")
    # silent-ok: an undecodable query value is treated as no token
    except UnicodeDecodeError:
        return None


OPEN_RECORD_WINDOW_SECONDS = 60


class NoticeClick(Resource):
    isLeaf = True

    def __init__(self, api: ModuleApi, config: "PangeaChatConfig"):
        super().__init__()
        self._api = api
        self._config = config
        # Per client address, for links that fail verification only: a class
        # opening the same email on one school network shares an address, and
        # a validly signed link always reaches the destination it names.
        self._rate_limiter = SlidingWindowRateLimiter(
            requests_per_burst=config.notice_public_requests_per_burst,
            burst_duration_seconds=config.notice_public_burst_duration_seconds,
        )
        # One open record per link per minute, so a link fetched over and over
        # cannot flood the person's DM; the redirect is never withheld.
        self._open_limiter = SlidingWindowRateLimiter(
            requests_per_burst=1, burst_duration_seconds=OPEN_RECORD_WINDOW_SECONDS
        )

    def render_GET(self, request: SynapseRequest):
        run_in_background(self._async_render_GET, request)
        return server.NOT_DONE_YET

    async def _async_render_GET(self, request: SynapseRequest) -> None:
        destination = app_url(
            self._config.app_base_url, activity_id=None, session_room_id=None
        )
        try:
            token = _first_arg(request, b"t")
            payload = self._verify(token)
            if payload is None:
                # An expired or forged link still lands the person in the app;
                # only the open goes unrecorded. The address limit only quiets
                # the log for a caller sending bad links in bulk.
                if not self._rate_limiter.is_rate_limited(
                    request.getClientAddress().host
                ):
                    logger.warning(
                        "notice click link invalid or expired; redirecting without record"
                    )
                respond_with_redirect(request, destination.encode("utf-8"))
                return
            destination = destination_url(
                self._config.app_base_url,
                token_destination(payload),
                self._config.notice_external_link_hosts,
                self._config.admin_dash_base_url,
                self._api.server_name,
            )
            if not self._open_limiter.is_rate_limited(str(token)):
                await self.record_open(payload)

            respond_with_redirect(request, destination.encode("utf-8"))
        except Exception:  # noqa: BLE001
            logger.exception("Error handling notice click")
            respond_with_redirect(request, destination.encode("utf-8"))

    def _verify(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        secret = token_secret(self._api, self._config)
        if secret is None:
            logger.error(
                "notice click link cannot be verified: no token secret configured"
            )
            return None
        payload = verify_token(secret, token, now_ms=now_ms(self._api))
        if payload is None or payload.get("k") != TOKEN_KIND_CLICK:
            return None
        if not isinstance(payload.get("u"), str):
            return None
        return payload

    async def record_open(self, payload: Dict[str, Any]) -> bool:
        """Persist the opened event; True when it was written."""
        if payload.get("o") == CLICK_ORIGIN_CLAIM_MAIL:
            # silent-ok: claim mail is not a notice in the bot DM, so there is no event to
            # record its open against; its links are signed for the destination only.
            return False
        room_id = payload.get("r")
        notice_event_id = payload.get("e")
        if not isinstance(room_id, str) or not isinstance(notice_event_id, str):
            logger.warning(
                "notice click carried no notice reference; open not recorded"
            )
            return False
        try:
            await self._api.create_and_send_event_into_room(
                {
                    "type": BOT_NOTICE_OPENED_EVENT_TYPE,
                    "room_id": room_id,
                    "sender": payload["u"],
                    "content": {
                        "notification_event_id": notice_event_id,
                        "check_in_type": payload.get("v") or "default",
                        "opened_at_ts": now_ms(self._api),
                        "link": (
                            payload.get("l")
                            if payload.get("l") in LINK_NAMES
                            else "cta"
                        ),
                        "destination_kind": token_destination(payload)["k"],
                    },
                }
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("notice open not recorded: %s", type(e).__name__)
            if not (isinstance(e, SynapseError) and e.code in _ROOM_REFUSAL_CODES):
                # Reported at most once in 15 minutes: a class clicking during
                # one outage is one failure.
                capture_throttled(
                    "notice_open_not_recorded",
                    "notice open could not be recorded",
                    level="error",
                    every_seconds=900.0,
                    tags={"error_type": type(e).__name__},
                )
            return False
        return True
