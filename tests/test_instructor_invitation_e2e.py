"""E2E: an additional instructor claims an existing course through a real
Synapse and its mail path (knock-with-code.instructions.md, "Codes, share kit
and existing courses"; create-course-space.instructions.md, "Claim reminders").

The invitation is prepared without mail, the caller's rendered email goes out
through the v2 reminder endpoint with the claim link as a slot, and the invitee
claims with the code in it. The claim promotes the invitee by editing the
course's power levels, which a real homeserver hands over as frozen event
content: the staging claim of 2026-10-10 failed there, which no unit double
reproduced.
"""

import asyncio
import re
import unittest
from typing import Any, Dict
from urllib.parse import quote

import requests

from synapse_pangea_chat.email_invite.course_space_defaults import (
    COURSE_OWNER_POWER_LEVEL,
)
from tests.base_e2e import BaseSynapseE2ETest
from tests.mock_cms_server import MockCmsServer
from tests.requested_course import claimed_course
from tests.smtp_sink import SmtpSink, body_text

KNOCK_WITH_CODE_PATH = "/_synapse/client/pangea/v1/knock_with_code"
INSTRUCTOR_INVITATIONS_PATH = "/_synapse/client/pangea/v2/instructor_invitations"
REMINDER_PATH = "/_synapse/client/pangea/v2/send_course_claim_reminder"
APP_BASE_URL = "https://app.example.test"


class TestInstructorInvitationE2E(BaseSynapseE2ETest):
    sink: SmtpSink
    cms: MockCmsServer
    cms_url: str

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.sink = SmtpSink().start()
        cls.addClassCleanup(cls.sink.stop)
        # Every invitation email asks the CMS whether its address refused it.
        cls.cms = MockCmsServer()
        cls.cms_url = cls.cms.start()
        cls.addClassCleanup(cls.cms.stop)

    def _post(self, path: str, token: str, body: Dict[str, Any]) -> requests.Response:
        return requests.post(
            f"{self.server_url}{path}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )

    def _get(self, path: str, token: str) -> requests.Response:
        return requests.get(
            f"{self.server_url}{path}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )

    def _join(self, token: str, room_id: str) -> requests.Response:
        return requests.post(
            f"{self.server_url}/_matrix/client/v3/rooms/"
            f"{quote(room_id, safe='')}/join",
            json={},
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )

    async def _claim(self, token: str, code: str, room_id: str) -> None:
        response = self._post(KNOCK_WITH_CODE_PATH, token, {"access_code": code})
        self.assertEqual(response.status_code, 200, response.text)
        # A claim joins the claimant server-side; a plain code knocks and is
        # invited, and the client then joins.
        answer = response.json()
        if answer.get("already_joined") == [room_id]:
            return
        self.assertEqual(answer["rooms"], [room_id], answer)
        for _ in range(10):
            if self._join(token, room_id).status_code == 200:
                return
            await asyncio.sleep(0.5)
        joined = self._join(token, room_id)
        self.assertEqual(joined.status_code, 200, joined.text)

    def _power_levels(self, token: str, room_id: str) -> Dict[str, Any]:
        response = self._get(
            f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}"
            "/state/m.room.power_levels",
            token,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_an_invited_instructor_claims_with_the_rendered_link(self) -> None:
        owner_email = f"owner+{self.tag}@school.example"
        colleague_email = f"colleague+{self.tag}@school.example"
        await self.homeserver(
            module_config={"app_base_url": APP_BASE_URL, "cms_base_url": self.cms_url},
            synapse_config_overrides={"email": self.sink.synapse_email_config()},
        )
        _, bot = await self.new_user("bot", admin=True)
        owner_id, owner = await self.new_user("owner")
        colleague_id, colleague = await self.new_user("colleague")

        # An existing course with a joined instructor: a requested course
        # its owner has claimed.
        room_id = claimed_course(
            self.server_url,
            self.sink,
            APP_BASE_URL,
            bot,
            owner,
            owner_email,
            f"e2e-instructor-course-{self.tag}",
            course_plan_id="plan-instructor",
        )
        levels = self._power_levels(owner, room_id)
        self.assertEqual(levels["users"].get(owner_id), COURSE_OWNER_POWER_LEVEL)

        # Prepared without mail; the answer carries neither address
        # nor code.
        prepared = self._post(
            INSTRUCTOR_INVITATIONS_PATH,
            bot,
            {
                "request_key": f"e2e-instructor-1-{self.tag}",
                "room_id": room_id,
                "teacher_email": colleague_email,
            },
        )
        self.assertEqual(prepared.status_code, 200, prepared.text)
        invitation_id = prepared.json()["invitation_id"]
        self.assertEqual(prepared.json()["status"], "prepared")
        self.assertNotIn(colleague_email, prepared.text)
        await asyncio.sleep(1)
        self.assertEqual(self.sink.messages_to(colleague_email), [])

        # The caller's rendered email, with the claim link as a slot.
        sent = self._post(
            REMINDER_PATH,
            bot,
            {
                "invitation_id": invitation_id,
                "subject": "Join Spanish 1 as an instructor",
                "body": "You were invited to teach Spanish 1.",
                "cta_label": "Accept",
                "html": '<p>You were invited.</p><a href="{{cta_url}}">Accept</a>',
                "text": "You were invited.\n\nAccept: {{cta_url}}",
                "receiving_reason": "A teacher of this course invited you.",
            },
        )
        self.assertEqual(sent.status_code, 200, sent.text)
        mail = self.sink.wait_for(colleague_email, "Join Spanish 1")
        self.assertIsNotNone(mail)
        assert mail is not None
        text = body_text(mail)
        self.assertNotIn("{{", text)
        found = re.search(re.escape(APP_BASE_URL) + r"/(\w+)", text)
        self.assertIsNotNone(found, text)
        assert found is not None
        code = found.group(1)

        # The claim: invited, joined and promoted to admin, never owner; the
        # owner untouched (admin-dash#584).
        await self._claim(colleague, code, room_id)
        levels = self._power_levels(colleague, room_id)
        self.assertEqual(levels["users"].get(colleague_id), 100)
        self.assertEqual(levels["users"].get(owner_id), COURSE_OWNER_POWER_LEVEL)

        listed = self._get(INSTRUCTOR_INVITATIONS_PATH + "?status=completed", bot)
        self.assertEqual(listed.status_code, 200, listed.text)
        # Every completed instructor invitation on the homeserver; this
        # test's course has exactly one.
        [row] = [r for r in listed.json()["invitations"] if r["room_id"] == room_id]
        self.assertEqual(
            (row["invitation_id"], row["claimant"], row["room_id"]),
            (invitation_id, colleague_id, room_id),
        )
        self.assertNotIn(colleague_email, listed.text)
        self.assertNotIn(code, listed.text)

        # The code is spent: a second use does not grant anything new.
        again = self._post(KNOCK_WITH_CODE_PATH, bot, {"access_code": code})
        self.assertNotEqual(again.status_code, 500, again.text)

        # Matrix enforces the roles (admin-dash#584): an admin can make an
        # admin but not an owner, and an owner can make an owner.
        server = owner_id.split(":", 1)[1]
        newcomer = f"@newcomer_{self.tag}:{server}"
        for token, user, level, status in (
            (colleague, newcomer, 100, 200),
            (colleague, newcomer, COURSE_OWNER_POWER_LEVEL, 403),
            (owner, colleague_id, COURSE_OWNER_POWER_LEVEL, 200),
        ):
            with self.subTest(user=user, level=level):
                content = self._power_levels(token, room_id)
                content["users"][user] = level
                put = requests.put(
                    f"{self.server_url}/_matrix/client/v3/rooms/"
                    f"{quote(room_id, safe='')}/state/m.room.power_levels",
                    headers={"Authorization": f"Bearer {token}"},
                    json=content,
                )
                self.assertEqual(put.status_code, status, put.text)
        levels = self._power_levels(owner, room_id)["users"]
        self.assertEqual(levels[newcomer], 100)
        self.assertEqual(levels[colleague_id], COURSE_OWNER_POWER_LEVEL)

    def _remind(self, token: str, invitation_id: str) -> requests.Response:
        return self._post(
            REMINDER_PATH,
            token,
            {
                "invitation_id": invitation_id,
                "subject": "Join Spanish 1 as an instructor",
                "body": "You were invited to teach Spanish 1.",
                "cta_label": "Accept",
                "html": '<p>You were invited.</p><a href="{{cta_url}}">Accept</a>',
                "text": "You were invited.\n\nAccept: {{cta_url}}",
                "receiving_reason": "A teacher of this course invited you.",
            },
        )

    async def test_a_contacts_refusal_stops_the_invitation_and_says_so(self) -> None:
        owner_email = f"owner-r+{self.tag}@school.example"
        refused_email = f"refused+{self.tag}@school.example"
        await self.homeserver(
            module_config={"app_base_url": APP_BASE_URL, "cms_base_url": self.cms_url},
            synapse_config_overrides={"email": self.sink.synapse_email_config()},
        )
        _, bot = await self.new_user("bot", admin=True)
        _, owner = await self.new_user("owner")
        room_id = claimed_course(
            self.server_url,
            self.sink,
            APP_BASE_URL,
            bot,
            owner,
            owner_email,
            f"e2e-instructor-refused-course-{self.tag}",
            course_plan_id="plan-instructor",
        )
        prepared = self._post(
            INSTRUCTOR_INVITATIONS_PATH,
            bot,
            {
                "request_key": f"e2e-instructor-refused-{self.tag}",
                "room_id": room_id,
                "teacher_email": refused_email,
            },
        )
        self.assertEqual(prepared.status_code, 200, prepared.text)
        invitation_id = prepared.json()["invitation_id"]

        # Refused: the answer names why, as the last attempt, and nothing goes out.
        self.cms.set_contact_refusal(refused_email, ["course_invite"])
        refused = self._remind(bot, invitation_id)
        self.assertEqual(refused.status_code, 200, refused.text)
        self.assertEqual(refused.json()["delivery_outcome"], "contact_refused")
        self.assertEqual(refused.json()["deliveries"][-1]["outcome"], "contact_refused")

        # A suppressed address is named as such.
        self.cms.set_contact_refusal(refused_email, [], suppressed=True)
        suppressed = self._remind(bot, invitation_id)
        self.assertEqual(suppressed.json()["delivery_outcome"], "contact_suppressed")

        # An unreadable CMS sends nothing either.
        self.cms.set_refusal_status(503)
        try:
            unreadable = self._remind(bot, invitation_id)
        finally:
            self.cms.set_refusal_status(200)
        self.assertEqual(unreadable.json()["delivery_outcome"], "contact_check_failed")
        await asyncio.sleep(1)
        self.assertEqual(self.sink.messages_to(refused_email), [])
        asked = [
            body
            for _, body in self.cms.refusal_asks
            if body["emails"] == [refused_email]
        ]
        self.assertEqual({body["category"] for body in asked}, {"course_invite"}, asked)

        # A refusal of other mail does not stop an invitation.
        self.cms.set_contact_refusal(refused_email, ["nudges", "marketing"])
        sent = self._remind(bot, invitation_id)
        self.assertEqual(sent.json()["delivery_outcome"], "accepted", sent.text)
        self.assertIsNotNone(self.sink.wait_for(refused_email, "Join Spanish 1"))

    async def test_an_accounts_refusal_stops_the_invitation_too(self) -> None:
        owner_email = f"owner-a+{self.tag}@school.example"
        invited_email = f"account-refused+{self.tag}@school.example"
        await self.homeserver(
            module_config={"app_base_url": APP_BASE_URL, "cms_base_url": self.cms_url},
            synapse_config_overrides={"email": self.sink.synapse_email_config()},
        )
        _, bot = await self.new_user("bot", admin=True)
        _, owner = await self.new_user("owner")
        invited_id, invited = await self.new_user("invited")
        bound = requests.put(
            f"{self.server_url}/_synapse/admin/v2/users/{quote(invited_id, safe='')}",
            json={"threepids": [{"medium": "email", "address": invited_email}]},
            headers={"Authorization": f"Bearer {bot}"},
            timeout=10,
        )
        self.assertIn(bound.status_code, (200, 201), bound.text)

        def set_preferences(content: Dict[str, Any]) -> None:
            put = requests.put(
                f"{self.server_url}/_matrix/client/v3/user/"
                f"{quote(invited_id, safe='')}/account_data/"
                "pangea.communication_preferences",
                json=content,
                headers={"Authorization": f"Bearer {invited}"},
                timeout=10,
            )
            self.assertEqual(put.status_code, 200, put.text)

        room_id = claimed_course(
            self.server_url,
            self.sink,
            APP_BASE_URL,
            bot,
            owner,
            owner_email,
            f"e2e-instructor-account-course-{self.tag}",
            course_plan_id="plan-instructor",
        )
        prepared = self._post(
            INSTRUCTOR_INVITATIONS_PATH,
            bot,
            {
                "request_key": f"e2e-instructor-account-{self.tag}",
                "room_id": room_id,
                "teacher_email": invited_email,
            },
        )
        self.assertEqual(prepared.status_code, 200, prepared.text)
        invitation_id = prepared.json()["invitation_id"]

        # Refused in the app: stopped, and named as a refusal.
        set_preferences({"version": 1, "refused": ["course_invite"], "all_off": False})
        refused = self._remind(bot, invitation_id)
        self.assertEqual(refused.status_code, 200, refused.text)
        self.assertEqual(refused.json()["delivery_outcome"], "contact_refused")
        await asyncio.sleep(1)
        self.assertEqual(self.sink.messages_to(invited_email), [])

        # Unsubscribed from all in the app: an invitation still goes.
        set_preferences({"version": 1, "refused": [], "all_off": True})
        sent = self._remind(bot, invitation_id)
        self.assertEqual(sent.json()["delivery_outcome"], "accepted", sent.text)
        self.assertIsNotNone(self.sink.wait_for(invited_email, "Join Spanish 1"))


if __name__ == "__main__":
    unittest.main()
