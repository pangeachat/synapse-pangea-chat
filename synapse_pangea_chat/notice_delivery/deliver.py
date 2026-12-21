"""Admin HTTP adapter and shared delivery service for persisted notices."""

from __future__ import annotations

import html
import json
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Dict, Iterable, Optional, cast

from synapse.api.constants import PresenceState
from synapse.api.errors import (
    AuthError,
    InvalidClientTokenError,
    MissingClientTokenError,
)
from synapse.http import server
from synapse.http.server import respond_with_json
from synapse.http.site import SynapseRequest
from synapse.logging.context import run_in_background
from synapse.module_api import ModuleApi
from twisted.web.resource import Resource

from synapse_pangea_chat.config import DEFAULT_NOTICE_EXTERNAL_LINK_HOSTS
from synapse_pangea_chat.direct_push.direct_push import DirectPush
from synapse_pangea_chat.direct_push.types import SendPushRequest
from synapse_pangea_chat.notice_delivery.categories import (
    COMMUNICATION_PREFERENCES_ACCOUNT_DATA_TYPE,
    DELIVERABLE_CATEGORIES,
    GLOBAL_OFF_CATEGORIES,
    is_refused,
    parse_preferences,
)
from synapse_pangea_chat.notice_delivery.common import (
    TEMPLATES_DIR,
    TOKEN_KIND_CLICK,
    TOKEN_KIND_UNSUBSCRIBE,
    category_label,
    click_url,
    item_slot,
    now_ms,
    public_baseurl,
    token_secret,
    unsubscribe_url,
)
from synapse_pangea_chat.notice_delivery.contact_refusal import (
    ContactRefusals,
    ContactRefusalUnavailable,
)
from synapse_pangea_chat.notice_delivery.delivery_log import (
    DeliveryConflict,
    DeliveryLog,
    DeliveryLogError,
)
from synapse_pangea_chat.notice_delivery.eligibility import NoticeEligibility
from synapse_pangea_chat.notice_delivery.push_rule import ensure_bot_notice_push_rule
from synapse_pangea_chat.notice_delivery.rate_limit import AdminRateLimiter
from synapse_pangea_chat.notice_delivery.request import (
    EMAIL_ONLY,
    SECONDARY_SLOT,
    Destination,
    NoticeRequest,
    is_structured,
)
from synapse_pangea_chat.notice_delivery.schedule import NoticeSchedule
from synapse_pangea_chat.notice_delivery.tokens import MILLISECONDS_PER_DAY, sign_token
from synapse_pangea_chat.notice_delivery.transport_claim import (
    PHASE_COMPLETE,
    PHASE_PENDING,
    TransportClaims,
)
from synapse_pangea_chat.sentry_capture import capture_exception, capture_throttled

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

logger = logging.getLogger("synapse.module.synapse_pangea_chat.notice_delivery.deliver")

BOT_NOTICE_EVENT_TYPE = "p.room.notice"
EMAIL_MEDIUM = "email"
MAX_SUBJECT_LENGTH = 120

# The one channel a use-available notice goes by, in this order: refused; in_app (presence
# online and currently_active); push (a pusher Sygnal accepted, see DirectPush); email (email
# enabled and a verified address); else none with a reason: email_disabled,
# no_email_address, no_public_baseurl, no_token_secret or send_failed, prefixed
# push_failed_then_ when a push device existed but every push failed. A forced push does not
# fall through to email, a forced email does not try push, and email-only categories go by
# email whatever the presence.
CHANNEL_REFUSED = "refused"
CHANNEL_IN_APP = "in_app"
CHANNEL_PUSH = "push"
CHANNEL_EMAIL = "email"
CHANNEL_NONE = "none"

# A failure that can repeat at every send of a batch while it lasts reaches
# Sentry at most once in this window per process, carrying its reason code and
# error type only; each send still logs its own warning.
FAILURE_REPORT_EVERY_SECONDS = 900.0


def _optional_str(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _push_content(body: Dict[str, Any], req: Optional[NoticeRequest]) -> Dict[str, Any]:
    """The push payload's content. A caller's structured push carries only
    ``pangea.*`` routing keys; the client's tap handler writes the opened record
    from ``check_in_type``, so the service sets it from the validated variant."""
    if not (req and req.push):
        return body.get("content") or {}
    content = dict(req.push.content)
    variant = _optional_str(body.get("variant"))
    if variant:
        content["check_in_type"] = variant
    return content


class DeliverNotice(Resource):
    isLeaf = True

    def __init__(
        self, api: ModuleApi, config: "PangeaChatConfig", direct_push: DirectPush
    ):
        super().__init__()
        self._api = api
        self._config = config
        self._hs = api._hs
        self._auth = self._hs.get_auth()
        self._store = self._hs.get_datastores().main
        self._direct_push = direct_push
        self._limiter = AdminRateLimiter(
            config.notice_admin_requests_per_minute, config.notice_admin_burst
        )
        self._delivery_log = DeliveryLog(api, config)
        self._contact_refusals = ContactRefusals(api, config)
        self._transport_claims = TransportClaims(api)
        self.schedule = NoticeSchedule(
            api, self._deliver_scheduled, config.notice_external_link_hosts
        )

        self._send_email_handler = self._hs.get_send_email_handler()
        self._app_name = self._hs.config.email.email_app_name
        [self._email_html, self._email_text] = api.read_templates(
            ["notice_email.html", "notice_email.txt"],
            custom_template_directory=TEMPLATES_DIR,
        )

    def render_POST(self, request: SynapseRequest):
        run_in_background(self._async_render_POST, request)
        return server.NOT_DONE_YET

    def render_GET(self, request: SynapseRequest):
        run_in_background(self._async_render_POST, request)
        return server.NOT_DONE_YET

    def render_DELETE(self, request: SynapseRequest):
        run_in_background(self._async_render_POST, request)
        return server.NOT_DONE_YET

    async def _async_render_POST(self, request: SynapseRequest) -> None:
        try:
            requester = await self._auth.get_user_by_req(request)
            requester_id = requester.user.to_string()
            if not await self._api.is_user_admin(requester_id):
                respond_with_json(
                    request, 403, {"error": "Admin access required"}, send_cors=True
                )
                return
            if self._limiter.is_rate_limited(requester_id):
                respond_with_json(
                    request, 429, {"error": "Rate limited"}, send_cors=True
                )
                return

            if request.method in (b"GET", b"DELETE"):
                args = cast(Dict[bytes, list[bytes]], request.args)
                values = args.get(b"schedule_id", [])
                if len(values) != 1:
                    raise ValueError("schedule_id is required")
                operation = (
                    self.schedule.cancel
                    if request.method == b"DELETE"
                    else self.schedule.get
                )
                response = await operation(values[0].decode("utf-8"))
                respond_with_json(request, 200, response, send_cors=True)
                return

            body = self._parse_body(request)
            if body is None:
                respond_with_json(
                    request, 400, {"error": "Invalid JSON"}, send_cors=True
                )
                return
            error = self._validate(body, self._config.notice_external_link_hosts)
            if error is not None:
                respond_with_json(request, 400, {"error": error}, send_cors=True)
                return

            response = await self.deliver(body, requested_by=requester_id)
            respond_with_json(
                request,
                202 if "schedule_id" in response else 200,
                response,
                send_cors=True,
            )
        except ValueError as error:
            respond_with_json(request, 400, {"error": str(error)}, send_cors=True)
        except DeliveryConflict as error:
            respond_with_json(request, 409, {"error": str(error)}, send_cors=True)
        except DeliveryLogError:
            logger.exception("Notice delivery log unavailable; delivery not started")
            respond_with_json(
                request,
                503,
                {"error": "Delivery log unavailable; reconcile run before retry"},
                send_cors=True,
            )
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
            logger.exception("Error in deliver_notice endpoint")
            respond_with_json(
                request, 500, {"error": "Internal server error"}, send_cors=True
            )

    @staticmethod
    def _parse_body(request: SynapseRequest) -> Optional[Dict[str, Any]]:
        try:
            content = request.content.read()
            parsed = json.loads(content) if content else {}
        # silent-ok: malformed body - the caller answers 400
        except (json.JSONDecodeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def _validate(
        body: Dict[str, Any], external_link_hosts: Optional[Iterable[str]] = None
    ) -> Optional[str]:
        if is_structured(body):
            try:
                NoticeRequest.parse(body, external_link_hosts=external_link_hosts)
            except ValueError as error:
                return str(error)
            return None
        if not _optional_str(body.get("user_id")):
            return "Missing user_id"
        category = _optional_str(body.get("category"))
        if category not in DELIVERABLE_CATEGORIES:
            return "category must be a deliverable catalog category"
        if not _optional_str(body.get("body")):
            return "Missing body"
        content = body.get("content")
        if content is not None and not isinstance(content, dict):
            return "content must be an object"
        if body.get("secondary_destination") is not None:
            # The flat body renders the module's own template, which has one
            # call to action; a second link needs caller-rendered email.
            return "secondary_destination requires structured email content"
        if body.get("item_destinations") is not None:
            # A list's links are slots in caller-rendered copy, which the flat body has none of.
            return "item_destinations requires structured email content"
        if body.get("destination") is not None:
            try:
                Destination.parse(
                    body["destination"],
                    (
                        DEFAULT_NOTICE_EXTERNAL_LINK_HOSTS
                        if external_link_hosts is None
                        else external_link_hosts
                    ),
                )
            except ValueError as error:
                return str(error)
        return None

    def _parse(self, body: Dict[str, Any]) -> NoticeRequest:
        return NoticeRequest.parse(
            body, external_link_hosts=self._config.notice_external_link_hosts
        )

    async def deliver(
        self, body: Dict[str, Any], *, requested_by: Optional[str] = None
    ) -> Dict[str, Any]:
        """Shared entry point for HTTP operators and trusted internal flows."""
        error = self._validate(body, self._config.notice_external_link_hosts)
        if error:
            raise ValueError(error)
        body = {**body, "_requested_by": requested_by or body.get("sender_id")}
        if "scheduled_at" in body:
            req = self._parse(body)
            await self._validate_scheduled_target(body, req)
            return await self.schedule.enqueue(body)
        return await self._deliver_now(body)

    async def _deliver_scheduled(self, body: Dict[str, Any]) -> Dict[str, Any]:
        # Revalidate persisted content and eligibility; never run through enqueue.
        self._parse(body)
        return await self._deliver_now(body)

    async def _validate_scheduled_target(
        self, body: Dict[str, Any], req: NoticeRequest
    ) -> None:
        sender = body["sender_id"]
        for admin in {sender, body.get("_requested_by", sender)}:
            if not self._api.is_mine(admin) or not await self._api.is_user_admin(admin):
                raise ValueError(
                    "Sender and requesting operator must be local server admins"
                )
        for user in (sender, req.user_id):
            (
                membership,
                _,
            ) = await self._store.get_local_current_membership_for_user_in_room(
                user, req.notice_room_id
            )
            if membership != "join":
                raise ValueError(
                    "Sender and recipient must be joined local room members"
                )
        if not self._config.notice_suppress_notice_push_rules:
            raise ValueError("Scheduled delivery requires native notice suppression")

    async def _deliver_now(self, body: Dict[str, Any]) -> Dict[str, Any]:
        body = dict(body)
        req = self._parse(body) if is_structured(body) else None
        record_id = None
        # The push stands in for the notice event, so it is sent as that event's
        # sender: a scheduled notice's sender_id, or the admin that asked when
        # there is no event to read (notice-delivery.instructions.md, "Direct push").
        body["_push_sender"] = body.get("sender_id") or body.get("_requested_by")

        if req is not None:
            if req.notice_event_id is not None:
                body["_push_sender"] = await self._validate_notice(req)
            if req.caller_owns_record:
                # The caller wrote the Notification_Log row and will write the receipt onto
                # it; this module touches the record not at all (engagement-system doc).
                # One delivery call per decision still means one transport: the claim
                # below is the module's own, keyed by the caller's row.
                record_id = req.notification_log_id
                assert record_id is not None
                claimed, previous = await self._transport_claims.claim(
                    record_id, req.user_id, body
                )
                if not claimed and previous is not None:
                    return {
                        **previous,
                        "notification_log_id": record_id,
                        "log_status": "caller",
                        "duplicate": True,
                    }
            else:
                record_id, previous = await self._delivery_log.reserve(req)
                if previous is not None:
                    # The stored summary holds no recipient id (#414); callers
                    # still get the same answer a first request gets.
                    return {
                        "user_id": req.user_id,
                        **previous,
                        "notification_log_id": record_id,
                        "log_status": "complete",
                        "duplicate": True,
                    }
        result: Dict[str, Any]
        if req is not None and req.notice_event_id is None:
            reason: Optional[str]
            try:
                await self._validate_scheduled_target(body, req)
            # silent-ok: expected eligibility changes become a recorded no-send
            # result in Notification_Log below, not an unreported failure.
            except ValueError:
                reason = "scheduled_target_ineligible"
            else:
                assert record_id is not None  # Structured delivery reserved above.
                reason = await NoticeEligibility(self._api, self._delivery_log).check(
                    body, req, record_id
                )
            if reason:
                result = {
                    "user_id": req.user_id,
                    "category": req.category,
                    "channel": CHANNEL_NONE,
                    "reason": reason,
                    "push": None,
                    "email": None,
                    "push_rule_installed": False,
                }
            else:
                result = await self._transport(body, req, record_id)
            req = replace(req, notice_event_id=body.get("notice_event_id"))
            result["notice_event_id"] = req.notice_event_id
            result["notice_room_id"] = req.notice_room_id
        else:
            result = await self._transport(body, req, record_id)
        if req is not None and req.caller_owns_record:
            assert record_id is not None
            result.update(notification_log_id=record_id, log_status="caller")
            uncertain = (result.get("reason") or "").endswith("send_failed")
            # The claim replays this on a retry: counts only, never device tokens.
            stored = dict(result)
            push = result.get("push")
            if push:
                stored["push"] = {
                    k: push.get(k) for k in ("attempted", "sent", "failed")
                }
            await self._transport_claims.finish(
                record_id, PHASE_PENDING if uncertain else PHASE_COMPLETE, stored
            )
        elif req is not None and record_id is not None:
            result.update(
                notification_log_id=record_id, log_status="complete", duplicate=False
            )
            if "scheduled_at" in body and (result.get("reason") or "").endswith(
                "send_failed"
            ):
                result["log_status"] = "pending_reconciliation"
            try:
                await self._delivery_log.finish(record_id, req, result)
            except Exception:
                # Delivery already happened. Report it, preserve the reservation,
                # and never turn a logging outage into a second transport send.
                logger.exception(
                    "Notice delivered but Notification_Log finalization failed: %s",
                    record_id,
                )
                result["log_status"] = "pending_reconciliation"
        return result

    async def _transport(
        self,
        body: Dict[str, Any],
        req: Optional[NoticeRequest],
        record_id: Optional[str],
    ) -> Dict[str, Any]:
        """One transport attempt. For a caller-owned record an exception after the claim
        leaves the claim uncertain with a sanitized reason, so a retry reconciles instead of
        sending again."""
        try:
            return await self._deliver_once(body, req)
        except Exception as error:
            if req is not None and req.caller_owns_record and record_id is not None:
                await self._transport_claims.mark_uncertain(
                    record_id, type(error).__name__
                )
            raise

    async def _validate_notice(self, req: NoticeRequest) -> str:
        """Checks the referenced notice and returns its sender."""
        assert req.notice_event_id is not None
        event = await self._store.get_event(req.notice_event_id, allow_none=True)
        if (
            event is None
            or event.type != BOT_NOTICE_EVENT_TYPE
            or event.room_id != req.notice_room_id
        ):
            raise ValueError(
                "notice_event_id must reference p.room.notice in notice_room_id"
            )
        if not await self._api.is_user_admin(event.sender):
            raise ValueError("Referenced notice must have an admin sender")
        membership, _ = await self._store.get_local_current_membership_for_user_in_room(
            req.user_id, req.notice_room_id
        )
        if membership != "join":
            raise ValueError(
                "Recipient must be a joined local member of the notice room"
            )
        return event.sender

    async def _deliver_once(
        self, body: Dict[str, Any], req: Optional[NoticeRequest]
    ) -> Dict[str, Any]:
        user_id = body["user_id"].strip()
        category = body["category"].strip()
        result: Dict[str, Any] = {
            "user_id": user_id,
            "category": category,
            "channel": CHANNEL_NONE,
            "reason": None,
            "push": None,
            "email": None,
            "push_rule_installed": False,
        }

        raw_preferences = await self._api.account_data_manager.get_global(
            user_id, COMMUNICATION_PREFERENCES_ACCOUNT_DATA_TYPE
        )
        preferences = parse_preferences(raw_preferences)
        if is_refused(preferences, category):
            result["channel"] = CHANNEL_REFUSED
            result["reason"] = (
                "all_off"
                if preferences.all_off and category in GLOBAL_OFF_CATEGORIES
                else "category_refused"
            )
            return result

        # A contact holding one of the account's confirmed addresses may have
        # refused this kind by its own unsubscribe link; that stops push and
        # in-app of the kind too. Every caller is checked, the runner's own rows
        # included: its scheduled sends go out later than its consent check.
        # Only nudge and marketing kinds ask; event mail never reaches here.
        if category in GLOBAL_OFF_CATEGORIES:
            try:
                contact = await self._contact_refusals.standing(user_id, category)
            except ContactRefusalUnavailable as error:
                logger.warning(
                    "notice not sent: contact refusal unreadable for category=%s: %s",
                    category,
                    error,
                )
                capture_exception(error)
                result["reason"] = error.reason
                return result
            if contact.refused:
                result["channel"] = CHANNEL_REFUSED
                result["reason"] = "contact_refused"
                return result

        if self._config.notice_suppress_notice_push_rules:
            result["push_rule_installed"] = await ensure_bot_notice_push_rule(
                self._api, user_id
            )

        if req is not None and req.notice_event_id is None:
            event = await self._api.create_and_send_event_into_room(
                {
                    "type": BOT_NOTICE_EVENT_TYPE,
                    "sender": body["sender_id"],
                    "room_id": req.notice_room_id,
                    "content": {
                        **body["notice_content"],
                        **(
                            {"pangea.schedule_id": body["_schedule_id"]}
                            if "_schedule_id" in body
                            else {}
                        ),
                    },
                }
            )
            body["notice_event_id"] = event.event_id
            if req.caller_owns_record and req.notification_log_id is not None:
                # Persist the event on the claim before any transport, so a crash
                # during SMTP or push leaves the reference reconciliation needs.
                await self._transport_claims.record_event(
                    req.notification_log_id, event.event_id
                )

        method = (
            req.method
            if req
            else ("email-only" if category in EMAIL_ONLY else "use-available")
        )
        if body.get("variant") == "allow_notifications":
            method = "in-app-only"
        if method == "in-app-only" or (
            method == "use-available" and await self._is_in_app(user_id)
        ):
            result["channel"] = CHANNEL_IN_APP
            result["reason"] = (
                "in_app_only" if method == "in-app-only" else "currently_active"
            )
            return result

        if method == "email-only":
            email = await self._send_email(
                body,
                user_id=user_id,
                category=category,
                req=req,
            )
            result["email"] = email
            result["channel"] = CHANNEL_EMAIL if email["sent"] else CHANNEL_NONE
            result["reason"] = email["reason"]
            return result

        push_request: Dict[str, Any] = {
            "user_id": user_id,
            "sender": body.get("_push_sender"),
            "body": req.push.body if req and req.push else body["body"],
            "title": req.push.title if req and req.push else body.get("title"),
            "room_id": _optional_str(body.get("notice_room_id")),
            "event_id": _optional_str(body.get("notice_event_id")),
            "type": BOT_NOTICE_EVENT_TYPE,
            "content": _push_content(body, req),
            "prio": "high",
        }
        push = await self._direct_push._send_push(
            user_id, None, cast(SendPushRequest, push_request), pusher_kinds=("http",)
        )
        result["push"] = push
        if push["sent"] > 0:
            result["channel"] = CHANNEL_PUSH
            return result

        if method == "push-only":
            result["reason"] = (
                "no_push_device" if push["attempted"] == 0 else "push_failed"
            )
            return result

        email = await self._send_email(
            body,
            user_id=user_id,
            category=category,
            req=req,
        )
        result["email"] = email
        if email["sent"]:
            result["channel"] = CHANNEL_EMAIL
        else:
            result["reason"] = (
                email["reason"]
                if push["attempted"] == 0
                else f"push_failed_then_{email['reason']}"
            )
        return result

    async def _is_in_app(self, user_id: str) -> bool:
        server_config = self._hs.config.server
        if getattr(server_config, "presence_enabled", True) is False:
            return False
        if getattr(server_config, "track_presence", True) is False:
            return False
        try:
            state = await self._hs.get_presence_handler().current_state_for_user(
                user_id
            )
        except Exception as e:  # noqa: BLE001
            # A presence read that fails must not block a notice the person is
            # otherwise due; the worst case is one push to someone in the app.
            logger.warning(
                "presence lookup failed for notice delivery: %s", type(e).__name__
            )
            capture_throttled(
                "notice_presence_read_failed",
                "notice delivery could not read presence",
                level="error",
                every_seconds=FAILURE_REPORT_EVERY_SECONDS,
                tags={"error_type": type(e).__name__},
            )
            return False
        # `currently_active` can survive an offline transition, so the state
        # itself must be online too; otherwise an offline person would read
        # as in-app and get nothing.
        return getattr(state, "state", None) == PresenceState.ONLINE and bool(
            getattr(state, "currently_active", False)
        )

    async def _first_email_address(self, user_id: str) -> Optional[str]:
        threepids = await self._store.user_get_threepids(user_id)
        for threepid in threepids:
            medium = getattr(threepid, "medium", None)
            address = getattr(threepid, "address", None)
            if medium is None and isinstance(threepid, dict):
                medium = threepid.get("medium")
                address = threepid.get("address")
            if medium == EMAIL_MEDIUM and isinstance(address, str) and address.strip():
                return address.strip()
        return None

    async def _send_email(
        self,
        body: Dict[str, Any],
        *,
        user_id: str,
        category: str,
        req: Optional[NoticeRequest] = None,
    ) -> Dict[str, Any]:
        if not self._config.notice_email_enabled:
            return {"sent": False, "reason": "email_disabled"}
        secret = token_secret(self._api, self._config)
        if secret is None:
            logger.error(
                "notice email skipped: no token secret (notice_token_secret or macaroon secret)"
            )
            return {"sent": False, "reason": "no_token_secret"}
        base = public_baseurl(self._api)
        if base is None:
            logger.error("notice email skipped: public_baseurl is not configured")
            return {"sent": False, "reason": "no_public_baseurl"}
        address = await self._first_email_address(user_id)
        if address is None:
            return {"sent": False, "reason": "no_email_address"}
        if category in GLOBAL_OFF_CATEGORIES:
            # A permanent bounce or a complaint stops mail to that one address;
            # push and in-app were tried first and are unaffected.
            try:
                suppressed = await self._contact_refusals.address_suppressed(
                    address, category
                )
            except ContactRefusalUnavailable as error:
                logger.warning(
                    "notice email not sent: suppression unreadable for category=%s: %s",
                    category,
                    error,
                )
                capture_exception(error)
                return {"sent": False, "reason": error.reason}
            if suppressed:
                return {"sent": False, "reason": "contact_suppressed"}

        now = now_ms(self._api)
        ttl_ms = self._config.notice_token_ttl_days * MILLISECONDS_PER_DAY
        variant = _optional_str(body.get("variant"))
        items: tuple = ()
        if req is not None:
            primary, secondary = req.destination, req.secondary_destination
            items = req.item_destinations
        else:
            primary = (
                Destination.parse(
                    body["destination"], self._config.notice_external_link_hosts
                )
                if body.get("destination") is not None
                else Destination.from_ids(body)
            )
            secondary = None

        def click_token(destination: Destination, link: str) -> str:
            # Each link is its own signed token naming its destination and
            # which link it is; `a`/`s` stay for links issued before `d`.
            return sign_token(
                secret,
                {
                    "k": TOKEN_KIND_CLICK,
                    "u": user_id,
                    "e": _optional_str(body.get("notice_event_id")),
                    "r": _optional_str(body.get("notice_room_id")),
                    "v": variant,
                    "a": _optional_str(body.get("activity_id")),
                    "s": _optional_str(body.get("session_room_id")),
                    "d": destination.compact(),
                    "l": link,
                },
                now_ms=now,
                ttl_ms=ttl_ms,
            )

        unsubscribe_token = sign_token(
            secret,
            {"k": TOKEN_KIND_UNSUBSCRIBE, "u": user_id, "c": category},
            now_ms=now,
            ttl_ms=ttl_ms,
        )
        cta_url = click_url(base, click_token(primary, "cta"))
        cta2_url = (
            click_url(base, click_token(secondary, "cta2")) if secondary else None
        )
        # Each item of a list is its own signed link, named by its place (item1 …).
        item_urls = {
            item_slot(i): click_url(base, click_token(dest, f"item{i}"))
            for i, dest in enumerate(items, start=1)
        }
        unsub_url = unsubscribe_url(base, unsubscribe_token)

        email_content = req.email if req else None
        subject = (
            email_content.subject
            if email_content
            else (
                _optional_str(body.get("email_subject"))
                or _optional_str(body.get("title"))
                or body["body"].strip()
            )
        )
        # A Subject header cannot carry line breaks; a multi-line body used
        # as the fallback subject would make the mailer reject the message.
        subject = " ".join(subject.split())[:MAX_SUBJECT_LENGTH]
        template_vars = {
            "app_name": self._app_name,
            "title": _optional_str(body.get("title")),
            "body": body.get("body", "").strip(),
            "cta_label": _optional_str(body.get("cta_label")) or "Open Pangea Chat",
            "cta_url": cta_url,
            "unsubscribe_url": unsub_url,
            "category_label": category_label(category),
            "postal_address": self._config.notice_email_postal_address or "",
            "receiving_reason": body.get("receiving_reason", ""),
        }
        if email_content:
            # Literal replacement only: never execute caller HTML as Jinja.
            replacements = {
                "{{cta_url}}": cta_url,
                "{{unsubscribe_url}}": unsub_url,
                "{{receiving_reason}}": email_content.receiving_reason,
                "{{postal_address}}": self._config.notice_email_postal_address or "",
            }
            if cta2_url is not None:
                replacements[SECONDARY_SLOT] = cta2_url
            replacements.update(item_urls)
            rendered_html, rendered_text = email_content.html, email_content.text

            for slot, value in replacements.items():
                rendered_html = rendered_html.replace(
                    slot, html.escape(value, quote=True)
                )
                rendered_text = rendered_text.replace(slot, value)
        else:
            rendered_html = self._email_html.render(**template_vars)
            rendered_text = self._email_text.render(**template_vars)
        headers = {
            "List-Unsubscribe": f"<{unsub_url}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }
        try:
            await self._send_email_handler.send_email(
                email_address=address,
                subject=subject,
                app_name=self._app_name,
                html=rendered_html,
                text=rendered_text,
                additional_headers=headers,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "notice email send failed for category=%s: %s",
                category,
                type(e).__name__,
            )
            capture_throttled(
                "notice_email_send_failed",
                "notice email send failed",
                level="error",
                every_seconds=FAILURE_REPORT_EVERY_SECONDS,
                tags={"error_type": type(e).__name__},
            )
            return {"sent": False, "reason": "send_failed"}
        return {"sent": True, "reason": None}
