"""Versioned operator API. Transport acceptance is not inbox delivery."""
from __future__ import annotations

import logging
import re

from synapse.api.errors import Codes, SynapseError
from synapse.http import server
from synapse.http.server import respond_with_json
from synapse.logging.context import run_in_background
from synapse.util.threepids import canonicalise_email
from twisted.mail.smtp import SMTPDeliveryError
from twisted.web.resource import Resource

from synapse_pangea_chat.email_invite.build_join_url import build_join_url
from synapse_pangea_chat.email_invite.course_claim_emails import (
    unsubscribe_url_problem,
    validate_claimed,
    validate_rendered,
)
from synapse_pangea_chat.email_invite.course_invitations import invitation_kind
from synapse_pangea_chat.email_invite.request_fields import (
    _capture_exception,
    _text_field,
)
from synapse_pangea_chat.notice_delivery.categories import (
    COMMUNICATION_PREFERENCES_ACCOUNT_DATA_TYPE,
    is_refused,
    parse_preferences,
)
from synapse_pangea_chat.notice_delivery.contact_refusal import (
    ContactRefusals,
    ContactRefusalUnavailable,
)
from synapse_pangea_chat.notice_delivery.request import Destination
from synapse_pangea_chat.room_code.code_lookup import new_unique_code
from synapse_pangea_chat.room_code.extract_body_json import extract_body_json
from synapse_pangea_chat.set_course_plan.set_course_plan import parse_request

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.email_invite.course_invitation_api"
)

#: The catalog category every course invitation email belongs to.
COURSE_INVITE_CATEGORY = "course_invite"


class _RoomPlanRefusal(SynapseError):
    """A set_course_plan refusal sent on with its body's own fields. That body
    can carry ``code`` (why the quest's Can-Do list could not be built), which
    ``additional_fields`` cannot: ``cs_error`` takes ``code`` as its errcode
    parameter, so the error dict raised TypeError in ``handle``'s own except
    clause and the request was never answered."""

    def __init__(self, status, msg, errcode, fields):
        super().__init__(status, msg, errcode)
        self._fields = fields

    def error_dict(self, config):
        return {**self._fields, "error": self.msg, "errcode": self.errcode}


class CourseInvitationAPI(Resource):
    def __init__(
        self,
        api,
        config,
        claims,
        invitations,
        mailer,
        mode,
        invitation_id=None,
        room_plan=None,
        contact_refusals=None,
    ):
        super().__init__()
        self.api, self.config, self.claims = api, config, claims
        self.invitations, self.mailer, self.mode = invitations, mailer, mode
        self.invitation_id = invitation_id
        # set_course_plan's room rewrite, for replacing a claimed course's plan.
        self.room_plan = room_plan
        # The CMS contact's refusal, read before every invitation email.
        self.contact_refusals = contact_refusals or ContactRefusals(api, config)
        self.isLeaf = mode != "status" or invitation_id is not None

    def getChild(self, path, request):
        return CourseInvitationAPI(
            self.api,
            self.config,
            self.claims,
            self.invitations,
            self.mailer,
            "status",
            path.decode("ascii", errors="replace"),
            self.room_plan,
            self.contact_refusals,
        )

    def render_GET(self, request):
        run_in_background(self.handle, request, "GET")
        return server.NOT_DONE_YET

    def render_POST(self, request):
        run_in_background(self.handle, request, "POST")
        return server.NOT_DONE_YET

    def render_DELETE(self, request):
        run_in_background(self.handle, request, "DELETE")
        return server.NOT_DONE_YET

    async def handle(self, request, method):
        try:
            requester = await self.api._hs.get_auth().get_user_by_req(request)
            operator = requester.user.to_string()
            if not await self.api.is_user_admin(operator):
                raise SynapseError(403, "Admin access required")
            if self.mode == "status" and method == "POST":
                body = await extract_body_json(request)
                if not isinstance(body, dict):
                    raise SynapseError(400, "Expected a JSON object")
                result = await self.replace(operator, body)
            elif self.mode == "status":
                if method == "DELETE":
                    await self.invitations.revoke(self.invitation_id)
                elif method != "GET":
                    raise SynapseError(405, "Method not allowed")
                result = await (
                    self.claims.status(self.invitation_id)
                    if self.invitation_id and self.invitation_id.startswith("!")
                    else self.invitations.status(self.invitation_id)
                )
            else:
                if method != "POST":
                    raise SynapseError(405, "Method not allowed")
                body = await extract_body_json(request)
                if not isinstance(body, dict):
                    raise SynapseError(400, "Expected a JSON object")
                result = await (
                    self.prepare(operator, body)
                    if self.mode == "prepare"
                    else self.remind(body)
                )
            respond_with_json(request, 200, result, send_cors=True)
        except SynapseError as error:
            if error.code >= 500:
                _capture_exception(error)
            respond_with_json(
                request, error.code, error.error_dict(None), send_cors=True
            )
        except Exception as error:
            logger.error("Course invitation request failed: %s", type(error).__name__)
            _capture_exception(
                RuntimeError(
                    "Course invitation request failed: " + type(error).__name__
                )
            )
            respond_with_json(
                request, 500, {"error": "Internal server error"}, send_cors=True
            )

    async def code(self):
        code = await new_unique_code(self.api._hs.get_datastores().main, self.claims)
        if code is None:
            raise SynapseError(503, "Unable to allocate a code")
        return code

    async def prepare(self, operator, body):
        key = _text_field(body, "request_key", 200)
        email = _text_field(body, "teacher_email", 320)
        spec = {}
        for field, limit in (
            ("title", 255),
            ("course_plan_id", 200),
            ("target_language", 35),
        ):
            value = _text_field(body, field, limit)
            if value is None:
                raise SynapseError(400, "Missing or invalid " + field)
            spec[field] = value
        if not key or not email or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise SynapseError(400, "Valid request_key and teacher_email are required")
        if not re.fullmatch(
            r"[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8})*", spec["target_language"]
        ):
            raise SynapseError(400, "target_language must be a language code")
        for field, limit in (
            ("description", 10000),
            ("image_url", 2048),
            ("request_summary", 5000),
        ):
            value = body.get(field, "")
            if not isinstance(value, str) or len(value) > limit:
                raise SynapseError(400, "Invalid " + field)
            spec[field] = value.strip()
        code = await self.code()
        ident, created = await self.invitations.prepare(
            operator, key, spec, email, code, self.api._hs.get_clock().time_msec()
        )
        # ``send_email: false`` prepares the invitation and sends nothing: the caller (the
        # engagement runner) sends the delivery itself through the reminder endpoint with its own
        # rendered copy, so the first email is content the runner owns, not a template here.
        send_email = body.get("send_email", True)
        if not isinstance(send_email, bool):
            raise SynapseError(400, "send_email must be a boolean")
        # The invitation is stored before any email goes out, so a failed send leaves it
        # prepared and eligible for an explicit resend.
        if created and send_email:
            await self.send(ident, code, email, spec=spec)
        return await self.invitations.status(ident)

    async def replace(self, operator, body):
        """Replace the invitation's course plan (create-course-space.instructions.md,
        "Replacing the course plan"): the preparation before the claim, the room
        after it."""
        if not self.invitation_id:
            raise SynapseError(405, "Method not allowed")
        if self.invitation_id.startswith("!"):
            raise SynapseError(
                400, "A legacy course is changed by room, with set_course_plan"
            )
        fields = {}
        for field, limit in (
            ("course_plan_id", 200),
            ("expected_course_plan_id", 200),
            ("title", 255),
        ):
            value = _text_field(body, field, limit)
            if value is None:
                raise SynapseError(400, "Missing or invalid " + field)
            fields[field] = value
        # The caller names the quest it expects the invitation to hold, so two replacements
        # cannot overwrite each other; a dry run makes the same checks and writes nothing
        # (create-course-space.instructions.md, "Managing an invitation").
        expected = fields.pop("expected_course_plan_id")
        # Required, as set_course_plan requires it: a missing one would clear the topic.
        description = body.get("description")
        if not isinstance(description, str) or len(description) > 10000:
            raise SynapseError(400, "Missing or invalid description")
        fields["description"] = description.strip()
        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            raise SynapseError(400, "dry_run must be a boolean")
        invitation = await self.invitations.get(self.invitation_id)
        if invitation is None:
            raise SynapseError(404, "Invitation not found")
        if (
            invitation["status"] == "completed"
            and invitation_kind(invitation) == "course"
        ):
            replacement = await self.replace_in_room(
                operator, invitation, expected, fields, dry_run
            )
        else:
            replacement = await self.invitations.replace_preparation(
                self.invitation_id,
                expected,
                fields,
                operator,
                self.api._hs.get_clock().time_msec(),
                dry_run,
            )
        logger.info(
            "Invitation %s course plan %s -> %s by %s (status %s, dry_run %s)",
            self.invitation_id,
            replacement["previous_course_plan_id"],
            fields["course_plan_id"],
            operator,
            invitation["status"],
            dry_run,
        )
        return {
            **await self.invitations.status(self.invitation_id),
            "replacement": {**replacement, "dry_run": dry_run},
        }

    async def replace_in_room(self, operator, invitation, expected, fields, dry_run):
        """A claimed course: set_course_plan's steps and refusals on its room, then
        the replacement is recorded, once the room holds the new quest."""
        # set_course_plan's own request rules, so its refusals are this route's too.
        request, error = parse_request(
            {
                "room_id": invitation["room_id"],
                "quest_id": fields["course_plan_id"],
                "expected_quest_id": expected,
                "title": fields["title"],
                "description": fields["description"],
                "dry_run": dry_run,
            }
        )
        if request is None:
            raise SynapseError(400, error)
        code, answer = await self.room_plan.apply(request, operator)
        if code != 200:
            extra = {k: v for k, v in answer.items() if k not in ("error", "errcode")}
            if "current_quest_id" in extra:
                # The name the preparation's refusal uses, so callers read one field.
                extra["current_course_plan_id"] = extra["current_quest_id"]
            raise _RoomPlanRefusal(
                code,
                answer.get("error", "Course plan replacement failed"),
                answer.get("errcode", Codes.UNKNOWN),
                extra,
            )
        quest = fields["course_plan_id"]
        held = invitation["specification"].get("course_plan_id")
        previous = answer["previous_quest_id"]
        # Also when the room already held the quest: a replacement whose record
        # failed after the room write is recorded when it is sent again, expecting
        # the new quest.
        if not dry_run and held != quest:
            try:
                await self.invitations.record_replacement(
                    invitation["invitation_id"],
                    previous if previous != quest else held,
                    fields,
                    operator,
                    self.api._hs.get_clock().time_msec(),
                )
            except Exception as error:
                logger.error(
                    "Invitation %s: room %s took course plan %s, but the replacement "
                    "was not recorded: %s",
                    invitation["invitation_id"],
                    invitation["room_id"],
                    quest,
                    type(error).__name__,
                )
                raise SynapseError(
                    500,
                    "The course took the new quest, but the replacement was not "
                    "recorded; send it again expecting the new quest",
                    additional_fields={"room": answer},
                ) from error
        return {
            "previous_course_plan_id": previous,
            "course_plan_id": quest,
            "room": answer,
        }

    async def remind(self, body):
        ident = _text_field(body, "invitation_id", 100)
        rendered = {
            name: _text_field(body, name, limit)
            for name, limit in (("subject", 200), ("body", 5000), ("cta_label", 60))
        }
        if not ident or not all(rendered.values()):
            raise SynapseError(
                400, "invitation_id, subject, body and cta_label are required"
            )
        # A caller that rendered the whole email sends html and text with the
        # claim link as a slot; the module fills the slots and sends that.
        if body.get("html") is not None or body.get("text") is not None:
            html = _text_field(body, "html", 384_000)
            text = _text_field(body, "text", 128_000)
            if not html or not text:
                raise SynapseError(400, "html and text must both be present")
            problem = validate_rendered(html, text)
            if problem:
                raise SynapseError(400, problem)
            reason = body.get("receiving_reason", "")
            if not isinstance(reason, str) or len(reason) > 2000:
                raise SynapseError(400, "Invalid receiving_reason")
            rendered.update(html=html, text=text, receiving_reason=reason.strip())
        if body.get("unsubscribe_url") is not None:
            # The caller holds the refusal and wrote its own link in; the module adds
            # the one-click headers for it and passes the link through.
            if "html" not in rendered:
                raise SynapseError(
                    400, "unsubscribe_url needs the rendered html and text"
                )
            problem = unsubscribe_url_problem(
                body["unsubscribe_url"], rendered["html"], rendered["text"]
            )
            if problem:
                raise SynapseError(400, problem)
            rendered["unsubscribe_url"] = body["unsubscribe_url"]
        send_to = _email_field(body, "send_to")
        claimed = self._claimed_email(body, self.config.notice_external_link_hosts)
        invitation = await self.invitations.get(ident)
        if not invitation:
            raise SynapseError(404, "Invitation not found")
        if invitation["status"] != "prepared" or not invitation["requested_email"]:
            raise SynapseError(
                409,
                "Recover partial claims before sending; completed or revoked invitations cannot be reminded",
            )
        if send_to is not None and not await self.invitations.set_delivery_address(
            ident, send_to
        ):
            raise SynapseError(409, "The invitation is no longer prepared")
        if claimed is not None:
            # Stored before the send, so the share kit at claim is the caller's whatever this
            # delivery's outcome.
            await self.invitations.store_claimed_email(
                ident, claimed, self.api._hs.get_clock().time_msec()
            )
        address = send_to or await self.invitations.delivery_address(ident)
        await self.send(ident, await self.code(), address, rendered=rendered)
        return await self.invitations.status(ident)

    @staticmethod
    def _claimed_email(body, external_link_hosts):
        """The caller-rendered email to send at the claim, validated, or None."""
        given = body.get("claimed_email")
        if given is None:
            return None
        if not isinstance(given, dict):
            raise SynapseError(400, "claimed_email must be an object")
        email = {
            "subject": _text_field(given, "subject", 200),
            "html": _text_field(given, "html", 384_000),
            "text": _text_field(given, "text", 128_000),
        }
        if not all(email.values()):
            raise SynapseError(400, "claimed_email needs subject, html and text")
        for field in ("destination", "secondary_destination"):
            if given.get(field) is None:
                email[field] = None
                continue
            try:
                # Stored before the course exists: a course or dashboard destination may
                # leave its course out for the claim to fill.
                email[field] = Destination.parse(
                    given[field],
                    external_link_hosts,
                    name=f"claimed_email.{field}",
                    claimed_course=True,
                ).as_request()
            except ValueError as error:
                raise SynapseError(400, str(error)) from error
        if email["secondary_destination"] is not None and email["destination"] is None:
            raise SynapseError(
                400, "claimed_email.secondary_destination needs a destination"
            )
        problem = validate_claimed(
            email["html"],
            email["text"],
            destination=email["destination"] is not None,
            secondary=email["secondary_destination"] is not None,
        )
        if problem:
            raise SynapseError(400, "claimed_email: " + problem)
        reason = given.get("receiving_reason", "")
        if not isinstance(reason, str) or len(reason) > 2000:
            raise SynapseError(400, "Invalid claimed_email.receiving_reason")
        email["receiving_reason"] = reason.strip()
        email["unsubscribe_url"] = None
        if given.get("unsubscribe_url") is not None:
            problem = unsubscribe_url_problem(
                given["unsubscribe_url"], email["html"], email["text"]
            )
            if problem:
                raise SynapseError(400, "claimed_email: " + problem)
            email["unsubscribe_url"] = given["unsubscribe_url"]
        return email

    async def send(self, ident, code, email, spec=None, rendered=None):
        clock = self.api._hs.get_clock()
        attempt = await self.invitations.begin_delivery(ident, code, clock.time_msec())
        # Recorded as the attempt's outcome, never as a send: a caller reads the
        # last attempt, so a refusal must not leave an earlier "accepted" last.
        refusal = await self._contact_refusal(ident, email)
        if refusal is not None:
            await self.invitations.finish_delivery(attempt, refusal, clock.time_msec())
            return
        try:
            url = build_join_url(self.config.app_base_url, code)
            if spec is not None:
                await self.mailer.send_course_ready(
                    email_address=email,
                    course_title=spec["title"],
                    course_description=spec["description"],
                    request_summary=spec["request_summary"] or None,
                    claim_url=url,
                    claim_code=code,
                    claims_by_address=True,
                    course_image_url=spec.get("image_url") or "",
                )
            else:
                await self.mailer.send_course_reminder(
                    email_address=email, claim_url=url, claim_code=code, **rendered
                )
        except Exception as error:
            # A transport exception may follow acceptance. Keep the link valid
            # and retain uncertain outcome; never claim it was not delivered.
            outcome = (
                "failed"
                if isinstance(error, SMTPDeliveryError) and 400 <= error.code < 600
                else "uncertain"
            )
            logger.error(
                "Invitation %s mail attempt %s outcome %s: %s",
                ident,
                attempt,
                outcome,
                type(error).__name__,
            )
            _capture_exception(
                RuntimeError("Course invitation mail failed: " + type(error).__name__)
            )
            await self.invitations.finish_delivery(attempt, outcome, clock.time_msec())
            return
        await self.invitations.finish_delivery(attempt, "accepted", clock.time_msec())

    async def _contact_refusal(self, ident, email):
        """Why the invitation email may not go to ``email``, or None.

        A course invitation is preference-refusable transactional mail. A
        person's refusals are kept in two records, both read: the account's
        ``pangea.communication_preferences`` when the address is confirmed on
        an account, and the CMS contact holding the address. A refusal of
        ``course_invite`` in either stops it, and so does a suppressed address
        or a disabled contact, but unsubscribe-from-all does not (engagement
        notices.instructions.md, "The preference centre"; ``is_refused`` and
        the CMS answer accordingly). An account refusal is recorded as
        ``contact_refused`` too: the outcome names the refusal, not which
        record held it. Consent that cannot be checked is not consent: an
        unreadable record sends nothing."""
        try:
            account_refused = await self._account_refused(email)
        except Exception as error:  # noqa: BLE001 - fail closed, captured below
            logger.error(
                "Invitation %s not sent: account check failed: %s",
                ident,
                type(error).__name__,
            )
            _capture_exception(
                RuntimeError(
                    "Course invitation account check failed: " + type(error).__name__
                )
            )
            return ContactRefusalUnavailable.reason
        if account_refused:
            logger.info("Invitation %s not sent: the account refused it", ident)
            return "contact_refused"
        try:
            standing = await self.contact_refusals.address_standing(
                email, COURSE_INVITE_CATEGORY
            )
        except ContactRefusalUnavailable as error:
            logger.error(
                "Invitation %s not sent: contact check failed: %s", ident, error
            )
            _capture_exception(
                RuntimeError("Course invitation contact check failed: " + str(error))
            )
            return ContactRefusalUnavailable.reason
        if standing.refused:
            logger.info("Invitation %s not sent: the contact refused it", ident)
            return "contact_refused"
        if standing.suppressed:
            logger.info("Invitation %s not sent: the address is suppressed", ident)
            return "contact_suppressed"
        return None

    async def _account_refused(self, email):
        """Whether the account that has ``email`` confirmed refused course
        invitations. Synapse binds an address to at most one account, and only
        once it is confirmed."""
        try:
            key = canonicalise_email(email)
        # silent-ok: an address Synapse cannot canonicalise is on no account
        except ValueError:
            return False
        user_id = await self.api._hs.get_datastores().main.get_user_id_by_threepid(
            "email", key
        )
        if not isinstance(user_id, str):
            return False
        preferences = parse_preferences(
            await self.api.account_data_manager.get_global(
                user_id, COMMUNICATION_PREFERENCES_ACCOUNT_DATA_TYPE
            )
        )
        return is_refused(preferences, COURSE_INVITE_CATEGORY)


def _email_field(body, name):
    """An optional email address in the request, canonicalised, or None."""
    value = body.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 320 or "@" not in value:
        raise SynapseError(400, f"{name} must be an email address")
    try:
        return canonicalise_email(value)
    except ValueError as error:
        raise SynapseError(400, f"{name} must be an email address") from error
