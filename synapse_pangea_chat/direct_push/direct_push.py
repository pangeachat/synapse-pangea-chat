from __future__ import annotations

import json
import logging
import secrets
import time
from io import BytesIO
from typing import TYPE_CHECKING, Any, Dict, Optional, cast

from synapse.api.errors import (
    AuthError,
    InvalidClientTokenError,
    MissingClientTokenError,
)
from synapse.http import server
from synapse.http.server import respond_with_json
from synapse.http.site import SynapseRequest
from synapse.logging.context import make_deferred_yieldable, run_in_background
from synapse.module_api import ModuleApi
from twisted.internet import reactor
from twisted.web.client import Agent, FileBodyProducer, readBody
from twisted.web.http_headers import Headers
from twisted.web.iweb import IBodyProducer
from twisted.web.resource import Resource

from synapse_pangea_chat.direct_push.is_rate_limited import is_rate_limited
from synapse_pangea_chat.direct_push.types import (
    DeviceStatus,
    SendPushRequest,
    SendPushResponse,
)

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

logger = logging.getLogger("synapse.module.synapse_pangea_chat.direct_push")


class DirectPush(Resource):
    """Admin-only roomless push endpoint.

    This path intentionally bypasses Matrix event persistence so callers can
    deliver a push payload without attaching it to any room. The tradeoff is
    that event-driven notification behavior, including normal email delivery,
    is not triggered automatically by default. Callers who want channel
    selection, refusals, the email leg or the click record use deliver_notice,
    which uses this as its push leg.

    The push names its sender: for a notice, the account that sent the notice
    event; for a bare send_push, the calling admin. It is never taken from the
    request body, because the client follows a notice's link only when its
    sender is that environment's bot (client notices.instructions.md).
    """

    isLeaf = True

    def __init__(self, api: ModuleApi, config: PangeaChatConfig):
        super().__init__()
        self._api = api
        self._config = config
        self._auth = self._api._hs.get_auth()
        self._datastores = self._api._hs.get_datastores()

    def render_POST(self, request: SynapseRequest):
        run_in_background(self._async_render_POST, request)
        return server.NOT_DONE_YET

    async def _async_render_POST(self, request: SynapseRequest):
        try:
            requester = await self._auth.get_user_by_req(request)
            requester_id = requester.user.to_string()

            if not await self._api.is_user_admin(requester_id):
                respond_with_json(
                    request, 403, {"error": "Admin access required"}, send_cors=True
                )
                return

            if is_rate_limited(requester_id, self._config):
                respond_with_json(
                    request, 429, {"error": "Rate limited"}, send_cors=True
                )
                return

            body = await self._extract_body_json(request)
            if body is None:
                respond_with_json(
                    request, 400, {"error": "Invalid JSON"}, send_cors=True
                )
                return

            target_user_id = body.get("user_id")
            if not target_user_id:
                respond_with_json(
                    request, 400, {"error": "Missing user_id"}, send_cors=True
                )
                return

            device_id = body.get("device_id")
            body_text = body.get("body")
            if not body_text:
                respond_with_json(
                    request, 400, {"error": "Missing body"}, send_cors=True
                )
                return

            if not self._config.send_push_sygnal_url:
                respond_with_json(
                    request,
                    500,
                    {"error": "send_push_sygnal_url is not configured"},
                    send_cors=True,
                )
                return

            # The push names its sender: the admin that asked for it, never a
            # caller-supplied or hardcoded account. The client follows a notice's
            # app path only when this is its environment's bot.
            body["sender"] = requester_id
            response = await self._send_push(target_user_id, device_id, body)
            respond_with_json(request, 200, response, send_cors=True)

        # silent-ok: the caller's auth failure, answered 401 (logged at INFO)
        except (AuthError, InvalidClientTokenError, MissingClientTokenError) as e:
            logger.info("Authentication failed: %s", e)
            respond_with_json(
                request,
                401,
                {"error": "Unauthorized", "errcode": "M_UNAUTHORIZED"},
                send_cors=True,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Error in direct_push endpoint")
            respond_with_json(
                request, 500, {"error": "Internal server error"}, send_cors=True
            )

    async def _extract_body_json(
        self, request: SynapseRequest
    ) -> Optional[SendPushRequest]:
        try:
            content = request.content.read()
            if not content:
                return cast(SendPushRequest, {})
            parsed = json.loads(content)
        # silent-ok: malformed body - the caller answers 400
        except (json.JSONDecodeError, ValueError):
            return None

        if not isinstance(parsed, dict):
            return None

        return cast(SendPushRequest, parsed)

    async def _send_push(
        self,
        target_user_id: str,
        device_id: Optional[str],
        req_body: SendPushRequest,
        pusher_kinds: Optional[tuple[str, ...]] = None,
    ) -> SendPushResponse:
        pushers = await self._get_pushers(target_user_id, device_id, pusher_kinds)

        response: SendPushResponse = {
            "user_id": target_user_id,
            "attempted": len(pushers),
            "sent": 0,
            "failed": 0,
            "devices": {},
            "errors": [],
        }

        if not pushers:
            return response

        event_id = (
            req_body.get("event_id")
            or f"push-{int(time.time())}-{secrets.token_hex(6)}"
        )

        for pusher in pushers:
            device_id_key = pusher.get("device_id", "unknown")
            status: DeviceStatus = {
                "sent": False,
                "app_id": pusher.get("app_id", ""),
                "pushkey": pusher.get("pushkey", ""),
            }

            try:
                payload = self._build_payload(event_id, req_body, pusher)
                success = await self._post_to_sygnal(
                    self._sygnal_url_for(pusher), payload
                )

                if success:
                    status["sent"] = True
                    response["sent"] += 1
                else:
                    response["failed"] += 1
                    status["error"] = "Sygnal returned error"
                    response["errors"].append(f"{device_id_key}: {status['error']}")

            except Exception as e:  # noqa: BLE001
                response["failed"] += 1
                status["error"] = str(e)
                response["errors"].append(f"{device_id_key}: {status['error']}")
                logger.exception("Error posting to Sygnal for %s", device_id_key)

            response["devices"][device_id_key] = status

        return response

    async def _get_pushers(
        self,
        user_id: str,
        device_id: Optional[str],
        pusher_kinds: Optional[tuple[str, ...]] = None,
    ) -> list[Dict[str, Any]]:
        """The user's enabled pushers, optionally only of the given kinds
        (``"http"`` for push devices; ``"email"`` pushers cannot be posted to
        Sygnal and only ever count as failures)."""
        pushers_iter = await self._datastores.main.get_pushers_by_user_id(user_id)
        pushers = []
        for pusher in pushers_iter:
            if not pusher.enabled:
                continue
            if (
                pusher_kinds is not None
                and getattr(pusher, "kind", None) not in pusher_kinds
            ):
                continue
            if device_id and pusher.device_id != device_id:
                continue
            pushkey_ts = getattr(pusher, "pushkey_ts", getattr(pusher, "ts", None))
            pushers.append(
                {
                    "device_id": pusher.device_id,
                    "app_id": pusher.app_id,
                    "pushkey": pusher.pushkey,
                    "pushkey_ts": pushkey_ts,
                    "data": pusher.data,
                }
            )
        return pushers

    def _build_payload(
        self,
        event_id: str,
        req_body: SendPushRequest,
        pusher: Dict[str, Any],
    ) -> Dict[str, Any]:
        return {
            "notification": {
                "event_id": event_id,
                "room_id": req_body.get("room_id"),
                "type": req_body.get("type", "m.room.message"),
                "sender": req_body.get("sender"),
                "sender_display_name": req_body.get("title") or "Pangea Bot",
                "room_name": "",
                "room_avatar_url": None,
                "prio": req_body.get("prio", "high"),
                "content": {
                    "msgtype": "m.text",
                    "body": req_body.get("body"),
                    **(req_body.get("content") or {}),
                },
                "counts": {"unread": 1, "missed_calls": 0},
                "devices": [
                    {
                        "app_id": pusher["app_id"],
                        "pushkey": pusher["pushkey"],
                        "pushkey_ts": pusher.get("pushkey_ts"),
                        "data": pusher["data"],
                        "tweaks": {},
                    }
                ],
            }
        }

    @staticmethod
    def _sygnal_accepted(payload: Dict[str, Any], raw_body: bytes) -> bool:
        """A 200 from Sygnal is not a delivery: its body lists pushkeys the
        gateway rejected (an expired or unregistered device token). A push to
        a rejected key was not sent, so the caller must not count it, or the
        notice delivery would report ``push`` and skip its email fallback."""
        if not raw_body.strip():
            return True
        try:
            parsed = json.loads(raw_body)
        except ValueError:
            logger.warning("Sygnal returned a non-JSON body; counting as failed")
            return False
        rejected = parsed.get("rejected") if isinstance(parsed, dict) else None
        if not rejected:
            return True
        devices = payload.get("notification", {}).get("devices", [])
        sent_keys = {d.get("pushkey") for d in devices if isinstance(d, dict)}
        if sent_keys & set(rejected):
            logger.warning("Sygnal rejected pushkey(s) for this device; not sent")
            return False
        return True

    def _sygnal_url_for(self, pusher: Dict[str, Any]) -> Optional[str]:
        """The Sygnal the device registered when it is an allowed one, else the
        configured default. A push token belongs to the Firebase project of the
        app build that registered it, and only the Sygnal holding that project's
        credentials can deliver to it: a production build signed in to staging
        registers production Sygnal (client deployment.instructions.md,
        "Environment switcher"). The allowlist exists because the device chooses
        this address and this transport skips Synapse's block on internal
        addresses; without it any account could aim the server at an internal
        host."""
        registered_url = (pusher.get("data") or {}).get("url")
        if registered_url in self._config.send_push_allowed_sygnal_urls:
            return registered_url
        return self._config.send_push_sygnal_url

    async def _post_to_sygnal(
        self, sygnal_url: Optional[str], payload: Dict[str, Any]
    ) -> bool:
        try:
            agent = Agent(reactor)
            if sygnal_url is None:
                return False
            url = sygnal_url.encode("utf-8")
            body_bytes = json.dumps(payload).encode("utf-8")

            producer = FileBodyProducer(BytesIO(body_bytes))

            response = await make_deferred_yieldable(
                agent.request(
                    b"POST",
                    url,
                    Headers({b"Content-Type": [b"application/json"]}),
                    cast(IBodyProducer, producer),
                )
            )

            raw_body = await make_deferred_yieldable(readBody(response))

            if response.code >= 400:
                logger.warning("Sygnal returned %s", response.code)
                return False

            return self._sygnal_accepted(payload, raw_body)
        except Exception:  # noqa: BLE001
            logger.exception("Error posting to Sygnal")
            return False
