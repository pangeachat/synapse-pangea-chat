"""Server-admin endpoint: stop missed-message email to one address of an account.

``POST /_synapse/client/pangea/v1/remove_email_pusher``

Synapse's admin API lists an account's pushers but cannot remove one, so mail
to an address that hard-bounces goes on for good (pangeachat/devops#317). This
removes the account's ``m.email`` pusher for the address and nothing else: the
address stays on the account, because password reset is sent to it, and phone
and web pushers are never matched.

It does not stop the pusher coming back. The app posts an email pusher for each
address on the account at a fresh sign-in, unless the person has refused
missed-message email, and when they turn that email on in settings. So a caller
must expect to remove the same one again.

POST with the address in the body: in a URL it would be written into Synapse's
access log.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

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
from synapse.types import UserID
from twisted.web.resource import Resource

from synapse_pangea_chat.access_levels import CONTENT, holds_level
from synapse_pangea_chat.email_pushers import remove_email_pushers
from synapse_pangea_chat.find_user_by_email.find_user_by_email import normalise_address
from synapse_pangea_chat.notice_delivery.rate_limit import SlidingWindowRateLimiter
from synapse_pangea_chat.request_body import extract_body_json

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.remove_email_pusher.remove_email_pusher"
)


class RemoveEmailPusher(Resource):
    isLeaf = True

    def __init__(self, api: ModuleApi, config: PangeaChatConfig):
        super().__init__()
        self._api = api
        self._auth = api._hs.get_auth()
        self._config = config
        self._rate_limiter = SlidingWindowRateLimiter(
            requests_per_burst=config.remove_email_pusher_requests_per_burst,
            burst_duration_seconds=config.remove_email_pusher_burst_duration_seconds,
        )

    def render_POST(self, request: SynapseRequest):
        run_in_background(self._async_render_POST, request)
        return server.NOT_DONE_YET

    async def _async_render_POST(self, request: SynapseRequest) -> None:
        try:
            requester = await self._auth.get_user_by_req(request)
            requester_id = requester.user.to_string()

            if self._rate_limiter.is_rate_limited(requester_id):
                respond_with_json(
                    request, 429, {"error": "Rate limited"}, send_cors=True
                )
                return

            if not await holds_level(self._api, self._config, requester_id, CONTENT):
                respond_with_json(
                    request,
                    403,
                    {"error": "Forbidden: content access required"},
                    send_cors=True,
                )
                return

            body = await extract_body_json(request)
            if not isinstance(body, dict):
                respond_with_json(
                    request,
                    400,
                    {"error": "Request body must be a JSON object"},
                    send_cors=True,
                )
                return

            user_id = body.get("user_id")
            if (
                not isinstance(user_id, str)
                or not UserID.is_valid(user_id)
                or not self._api.is_mine(user_id)
            ):
                respond_with_json(
                    request,
                    400,
                    {"error": "'user_id' must be the full ID of a local user"},
                    send_cors=True,
                )
                return

            address = normalise_address(body.get("address"))
            if address is None:
                respond_with_json(
                    request,
                    400,
                    {"error": "'address' must be a valid email address"},
                    send_cors=True,
                )
                return

            removed = await remove_email_pushers(self._api, user_id, address=address)
            # The account and the count, never the address.
            logger.info(
                "%s removed %d email pusher(s) of %s", requester_id, removed, user_id
            )
            respond_with_json(
                request, 200, {"user_id": user_id, "removed": removed}, send_cors=True
            )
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
        except Exception:
            logger.exception("Error removing an email pusher")
            respond_with_json(
                request, 500, {"error": "Internal server error"}, send_cors=True
            )
