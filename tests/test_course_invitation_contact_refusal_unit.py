"""A course invitation email asks the CMS whether the invited address's
contact refused course invitations, or is suppressed, before it goes out; a
refused send is recorded as the attempt's outcome, never as a send."""

import unittest
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from synapse_pangea_chat.config import PangeaChatConfig
from synapse_pangea_chat.notice_delivery.contact_refusal import (
    ContactRefusals,
    ContactRefusalUnavailable,
    ContactStanding,
)

CAPTURE = "synapse_pangea_chat.email_invite.course_invitation_api._capture_exception"
SPEC = {
    "title": "Spanish 1",
    "description": "",
    "request_summary": "",
    "image_url": "",
}
RENDERED = {"subject": "s", "body": "b", "cta_label": "Accept"}


class TestInvitationSendAsksTheContact(unittest.IsolatedAsyncioTestCase):
    def _resource(self, standing=None, error=None, account=None, preferences=None):
        from synapse_pangea_chat.email_invite.course_invitation_api import (
            CourseInvitationAPI,
        )

        api: Any = MagicMock()
        api._hs.get_clock.return_value.time_msec.return_value = 5
        # The account that has the address confirmed, and its refusals.
        self.lookup = AsyncMock(return_value=account)
        api._hs.get_datastores.return_value.main.get_user_id_by_threepid = self.lookup
        self.get_global = AsyncMock(return_value=preferences)
        api.account_data_manager.get_global = self.get_global
        invitations = MagicMock()
        invitations.begin_delivery = AsyncMock(return_value="attempt-1")
        invitations.finish_delivery = AsyncMock()
        mailer = MagicMock()
        mailer.send_course_ready = AsyncMock()
        mailer.send_course_reminder = AsyncMock()
        refusals = MagicMock()
        refusals.address_standing = AsyncMock(
            return_value=standing or ContactStanding(), side_effect=error
        )
        resource = CourseInvitationAPI(
            api,
            PangeaChatConfig(),
            MagicMock(),
            invitations,
            mailer,
            "reminder",
            contact_refusals=refusals,
        )
        return resource, invitations, mailer, refusals

    def _finished_with(self, invitations) -> str:
        invitations.finish_delivery.assert_awaited_once()
        attempt, outcome, _ = invitations.finish_delivery.await_args.args
        self.assertEqual(attempt, "attempt-1")
        return outcome

    async def test_nothing_refused_sends_and_asks_about_the_invited_address(
        self,
    ) -> None:
        r, invitations, mailer, refusals = self._resource()
        await r.send("inv-1", "c0de123", "t@x.org", spec=SPEC)
        refusals.address_standing.assert_awaited_once_with("t@x.org", "course_invite")
        mailer.send_course_ready.assert_awaited_once()
        self.assertEqual(self._finished_with(invitations), "accepted")

    async def test_a_refused_delivery_email_is_not_sent(self) -> None:
        r, invitations, mailer, _ = self._resource(ContactStanding(refused=True))
        await r.send("inv-1", "c0de123", "t@x.org", spec=SPEC)
        mailer.send_course_ready.assert_not_awaited()
        self.assertEqual(self._finished_with(invitations), "contact_refused")

    async def test_a_refused_reminder_is_not_sent(self) -> None:
        r, invitations, mailer, _ = self._resource(ContactStanding(refused=True))
        await r.send("inv-1", "c0de123", "t@x.org", rendered=RENDERED)
        mailer.send_course_reminder.assert_not_awaited()
        self.assertEqual(self._finished_with(invitations), "contact_refused")

    async def test_a_suppressed_address_is_not_sent_to(self) -> None:
        r, invitations, mailer, _ = self._resource(ContactStanding(suppressed=True))
        await r.send("inv-1", "c0de123", "t@x.org", rendered=RENDERED)
        mailer.send_course_reminder.assert_not_awaited()
        self.assertEqual(self._finished_with(invitations), "contact_suppressed")

    async def test_a_refusal_is_named_before_a_suppression(self) -> None:
        r, invitations, _, _ = self._resource(
            ContactStanding(refused=True, suppressed=True)
        )
        await r.send("inv-1", "c0de123", "t@x.org", spec=SPEC)
        self.assertEqual(self._finished_with(invitations), "contact_refused")

    async def test_an_unreadable_cms_sends_nothing_and_is_captured(self) -> None:
        r, invitations, mailer, _ = self._resource(
            error=ContactRefusalUnavailable("CMS answered 503")
        )
        with patch(CAPTURE) as capture:
            await r.send("inv-1", "c0de123", "t@x.org", spec=SPEC)
        mailer.send_course_ready.assert_not_awaited()
        self.assertEqual(self._finished_with(invitations), "contact_check_failed")
        capture.assert_called_once()

    async def test_a_child_resource_asks_the_same_reader(self) -> None:
        r, _, _, refusals = self._resource()
        child = r.getChild(b"inv-1", MagicMock())
        self.assertIs(child.contact_refusals, refusals)


class TestInvitationSendAsksTheAccount(TestInvitationSendAsksTheContact):
    """The account that has the invited address confirmed is the second
    record of the person's refusals."""

    async def test_an_account_refusal_stops_it_and_reads_as_a_refusal(self) -> None:
        r, invitations, mailer, refusals = self._resource(
            account="@t:x.org", preferences={"refused": ["course_invite"]}
        )
        await r.send("inv-1", "c0de123", "T@X.org", rendered=RENDERED)
        self.lookup.assert_awaited_once_with("email", "t@x.org")
        self.assertEqual(
            self.get_global.await_args.args,
            ("@t:x.org", "pangea.communication_preferences"),
        )
        mailer.send_course_reminder.assert_not_awaited()
        self.assertEqual(self._finished_with(invitations), "contact_refused")

    async def test_unsubscribe_from_all_on_the_account_does_not_stop_it(self) -> None:
        r, invitations, mailer, refusals = self._resource(
            account="@t:x.org", preferences={"all_off": True, "refused": ["campaigns"]}
        )
        await r.send("inv-1", "c0de123", "t@x.org", spec=SPEC)
        mailer.send_course_ready.assert_awaited_once()
        refusals.address_standing.assert_awaited_once()
        self.assertEqual(self._finished_with(invitations), "accepted")

    async def test_an_address_on_no_account_reads_only_the_contact(self) -> None:
        r, invitations, mailer, refusals = self._resource()
        await r.send("inv-1", "c0de123", "t@x.org", spec=SPEC)
        self.get_global.assert_not_awaited()
        refusals.address_standing.assert_awaited_once()
        self.assertEqual(self._finished_with(invitations), "accepted")

    async def test_an_unreadable_account_sends_nothing_and_is_captured(self) -> None:
        r, invitations, mailer, _ = self._resource(account="@t:x.org")
        self.get_global.side_effect = RuntimeError("db")
        with patch(CAPTURE) as capture:
            await r.send("inv-1", "c0de123", "t@x.org", spec=SPEC)
        mailer.send_course_ready.assert_not_awaited()
        self.assertEqual(self._finished_with(invitations), "contact_check_failed")
        capture.assert_called_once()


class TestAddressStanding(unittest.IsolatedAsyncioTestCase):
    CMS_REQUEST = "synapse_pangea_chat.notice_delivery.contact_refusal.cms_request"

    async def test_asks_about_the_one_address_and_reads_both_answers(self) -> None:
        refusals = ContactRefusals(MagicMock(), PangeaChatConfig())
        with patch(
            self.CMS_REQUEST,
            new=AsyncMock(return_value=(200, b'{"refused": true, "suppressed": true}')),
        ) as ask:
            standing = await refusals.address_standing("t@x.org", "course_invite")
        self.assertEqual(standing, ContactStanding(refused=True, suppressed=True))
        assert ask.await_args is not None
        self.assertEqual(
            ask.await_args.kwargs["body"],
            {"emails": ["t@x.org"], "category": "course_invite"},
        )

    async def test_an_answer_of_the_wrong_shape_raises(self) -> None:
        refusals = ContactRefusals(MagicMock(), PangeaChatConfig())
        with patch(self.CMS_REQUEST, new=AsyncMock(return_value=(200, b"{}"))):
            with self.assertRaises(ContactRefusalUnavailable):
                await refusals.address_standing("t@x.org", "course_invite")


if __name__ == "__main__":
    unittest.main()
