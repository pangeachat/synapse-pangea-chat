"""Invitation and code-preview failures that were answered without a report:
each now reaches Sentry by its reason code and error type only, and each
expected state reports nothing. Behaviour and answers are unchanged."""

from __future__ import annotations

import unittest
from typing import Any, Dict, List, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

from synapse.api.errors import SynapseError
from twisted.internet.error import ConnectionRefusedError
from twisted.mail.smtp import SMTPDeliveryError

from synapse_pangea_chat.email_invite.invite_by_email import InviteByEmail
from synapse_pangea_chat.preview_with_code.preview_with_code import PreviewWithCode
from tests.test_seat_invitations_unit import INVITED, ROOM, TEACHER, _Base

SEND_CAPTURE = "synapse_pangea_chat.student_invitations.api.capture_throttled"
INVITE_MODULE = "synapse_pangea_chat.email_invite.invite_by_email"
PREVIEW_MODULE = "synapse_pangea_chat.preview_with_code.preview_with_code"
ADDRESS = "alice@school.example"


# Built as Twisted's SMTP client raises them (``SenderMixin.sentMail``): the
# top-level code is the server's last reply, and ``addresses`` holds the reply
# to each RCPT.
def _recipient_refused(address: str) -> SMTPDeliveryError:
    return SMTPDeliveryError(
        550, b"No recipients accepted", b"", [(address.encode(), 550, b"no user")]
    )


def _message_refused(address: str) -> SMTPDeliveryError:
    """A 5xx after DATA, with the recipient accepted."""
    return SMTPDeliveryError(
        554, b"message refused", b"", [(address.encode(), 250, b"ok")]
    )


def _sender_refused() -> SMTPDeliveryError:
    """A 5xx at MAIL FROM, before any recipient is asked."""
    return SMTPDeliveryError(550, b"sender refused", b"", [])


class TestStudentInvitationSendReachesSentry(_Base):
    """The teacher's send route: a mail service failure is reported; an
    address the mail server rejected is the teacher's to correct."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.h.rooms.codes[ROOM] = "cl4sscd"

    async def _send(self) -> Dict[str, Any]:
        (row,) = await self.h.add(INVITED)
        status, body = await self.h.handlers.send(
            TEACHER,
            {
                "room_id": ROOM,
                "items": [
                    {"invitation_id": row["invitation_id"], "expected_send_count": 0}
                ],
            },
        )
        self.assertEqual(status, 200, body)
        return body["results"][0]

    async def test_a_mail_service_failure_is_reported(self):
        self.h.mailer.fail_with = ConnectionRefusedError("smtp down for " + INVITED)
        with patch(SEND_CAPTURE) as capture:
            result = await self._send()
        self.assertEqual(
            (result["outcome"], result["reason"]), ("failed", "mail_error")
        )
        capture.assert_called_once_with(
            "student_invitation_send_failed",
            "student invitation email send failed",
            level="error",
            every_seconds=900.0,
            tags={"error_type": "ConnectionRefusedError"},
        )
        self.assertNotIn(INVITED, str(capture.mock_calls))

    async def test_a_rejected_address_reports_nothing(self):
        self.h.mailer.fail_with = _recipient_refused(INVITED)
        with patch(SEND_CAPTURE) as capture:
            result = await self._send()
        self.assertEqual(
            (result["outcome"], result["reason"]), ("failed", "address_rejected")
        )
        capture.assert_not_called()

    async def test_a_message_or_sender_refused_with_a_5xx_is_reported(self):
        # Classed ``address_rejected`` for the teacher, as before, but it is
        # the mail service refusing every send, not this address.
        for error in (_message_refused(INVITED), _sender_refused()):
            with self.subTest(error.resp):
                self.h = type(self.h)()
                self.h.rooms.codes[ROOM] = "cl4sscd"
                self.h.mailer.fail_with = error
                with patch(SEND_CAPTURE) as capture:
                    result = await self._send()
                self.assertEqual(
                    (result["outcome"], result["reason"]),
                    ("failed", "address_rejected"),
                )
                capture.assert_called_once_with(
                    "student_invitation_send_failed",
                    "student invitation email send failed",
                    level="error",
                    every_seconds=900.0,
                    tags={"error_type": "SMTPDeliveryError"},
                )
                self.assertNotIn(INVITED, str(capture.mock_calls))

    async def test_a_sent_invitation_reports_nothing(self):
        with patch(SEND_CAPTURE) as capture:
            result = await self._send()
        self.assertEqual(result["outcome"], "sent")
        capture.assert_not_called()


def _invite_by_email(send_email: AsyncMock) -> InviteByEmail:
    api = MagicMock()
    api._hs.get_auth.return_value.get_user_by_req = AsyncMock(
        return_value=MagicMock(user=MagicMock(to_string=lambda: TEACHER))
    )
    api._hs.get_send_email_handler.return_value.send_email = send_email
    template = MagicMock()
    template.render.return_value = "rendered"
    api.read_templates.return_value = [template, template]
    config = MagicMock(app_base_url="https://app.example")
    resource = InviteByEmail(api, config)
    resource._get_user_power_level = AsyncMock(return_value=100)
    resource._get_room_name = AsyncMock(return_value="Spanish 1")
    resource._get_room_topic = AsyncMock(return_value="")
    resource._get_room_avatar = AsyncMock(return_value=None)
    resource._get_access_code = AsyncMock(return_value="cl4sscd")
    resource._get_inviter_names = AsyncMock(return_value=["Teacher"])
    return resource


class TestInviteByEmailReachesSentry(unittest.IsolatedAsyncioTestCase):
    """The per-address invitation path sent before seats."""

    async def _post(
        self, send_email: AsyncMock
    ) -> Tuple[MagicMock, Tuple[int, Dict[str, Any]]]:
        resource = _invite_by_email(send_email)
        with (
            patch(
                f"{INVITE_MODULE}.extract_body_json",
                new=AsyncMock(return_value={"room_id": ROOM, "emails": [ADDRESS]}),
            ),
            patch(f"{INVITE_MODULE}.respond_with_json") as respond,
            patch(f"{INVITE_MODULE}.capture_throttled") as capture,
        ):
            await resource._async_render_POST(MagicMock())
        respond.assert_called_once()
        _request, status, body = respond.call_args.args
        return capture, (status, body)

    async def test_a_mail_service_failure_is_reported(self):
        capture, (status, body) = await self._post(
            AsyncMock(side_effect=ConnectionRefusedError("refused " + ADDRESS))
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["emailed"], [])
        self.assertEqual([e["email"] for e in body["errors"]], [ADDRESS])
        capture.assert_called_once_with(
            "invite_by_email_send_failed",
            "invite by email send failed",
            level="error",
            every_seconds=900.0,
            tags={"error_type": "ConnectionRefusedError"},
        )
        self.assertNotIn("alice", str(capture.mock_calls))

    async def test_a_rejected_address_reports_nothing(self):
        capture, (status, body) = await self._post(
            AsyncMock(side_effect=_recipient_refused(ADDRESS))
        )
        self.assertEqual(status, 200)
        self.assertEqual([e["email"] for e in body["errors"]], [ADDRESS])
        capture.assert_not_called()

    async def test_a_message_or_sender_refused_with_a_5xx_is_reported(self):
        for error in (_message_refused(ADDRESS), _sender_refused()):
            with self.subTest(error.resp):
                capture, (status, body) = await self._post(AsyncMock(side_effect=error))
                self.assertEqual(status, 200)
                self.assertEqual([e["email"] for e in body["errors"]], [ADDRESS])
                capture.assert_called_once_with(
                    "invite_by_email_send_failed",
                    "invite by email send failed",
                    level="error",
                    every_seconds=900.0,
                    tags={"error_type": "SMTPDeliveryError"},
                )
                self.assertNotIn("alice", str(capture.mock_calls))

    async def test_a_sent_invitation_reports_nothing(self):
        capture, (status, body) = await self._post(AsyncMock())
        self.assertEqual((status, body["emailed"]), (200, [ADDRESS]))
        capture.assert_not_called()


def _preview(error: Exception) -> PreviewWithCode:
    api = MagicMock()
    api._hs.get_auth.return_value.get_user_by_req = AsyncMock(
        return_value=MagicMock(user=MagicMock(to_string=lambda: TEACHER))
    )
    claim_store = MagicMock()
    claim_store.invitations.for_code = AsyncMock(side_effect=error)
    return PreviewWithCode(api, MagicMock(), claim_store, provisioner=MagicMock())


class TestPreviewWithCodeReachesSentry(unittest.IsolatedAsyncioTestCase):
    """A server fault raised as a SynapseError is reported; the designed
    refusals (4xx) are not. The status answered is unchanged."""

    async def _post(self, error: Exception) -> Tuple[MagicMock, List[Any]]:
        resource = _preview(error)
        with (
            patch(f"{PREVIEW_MODULE}.is_rate_limited", return_value=False),
            patch(
                f"{PREVIEW_MODULE}.extract_body_json",
                new=AsyncMock(return_value={"access_code": "abc2def"}),
            ),
            patch(f"{PREVIEW_MODULE}.respond_with_json") as respond,
            patch(f"{PREVIEW_MODULE}.capture_throttled") as capture,
        ):
            await resource._async_render_POST(MagicMock())
        respond.assert_called_once()
        return capture, list(respond.call_args.args)

    async def test_a_server_fault_is_reported_and_answered_with_its_status(self):
        capture, (_request, status, _body) = await self._post(
            SynapseError(500, "store failed for abc2def")
        )
        self.assertEqual(status, 500)
        capture.assert_called_once_with(
            "preview_with_code_failed",
            "preview with code failed",
            level="error",
            every_seconds=900.0,
            tags={"error_type": "SynapseError"},
        )
        self.assertNotIn("abc2def", str(capture.mock_calls))

    async def test_a_refusal_reports_nothing(self):
        for code, errcode in (
            (404, "ORG.PANGEA.CODE_NOT_FOUND"),
            (409, "ORG.PANGEA.COURSE_NOT_CREATED"),
        ):
            with self.subTest(code):
                capture, (_request, status, _body) = await self._post(
                    SynapseError(code, "refused", errcode)
                )
                self.assertEqual(status, code)
                capture.assert_not_called()


if __name__ == "__main__":
    unittest.main()
