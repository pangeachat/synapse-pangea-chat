"""E2E: a course admin invites a fellow teacher from the dashboard's Add
teachers, through a real Synapse and its mail path (email_invite/
teacher_invitations.py; knock-with-code.instructions.md, "Codes, share kit and
existing courses").

The invitation is emailed by the module itself, with the course admin's own
token; the invitee claims with the code in the email and becomes a course
admin; the operator list says the dashboard sent it, so the engagement runner
leaves it alone. A scheduled one is not emailed until its time, and a withdrawn
one no longer opens.
"""

import asyncio
import re
import time
import unittest
from typing import Any, Dict
from urllib.parse import quote

import requests

from tests.base_e2e import BaseSynapseE2ETest
from tests.mock_cms_server import MockCmsServer
from tests.requested_course import claimed_course
from tests.smtp_sink import SmtpSink, body_text

KNOCK_WITH_CODE_PATH = "/_synapse/client/pangea/v1/knock_with_code"
TEACHER_INVITATIONS_PATH = "/_synapse/client/pangea/v2/course_teacher_invitations"
INSTRUCTOR_INVITATIONS_PATH = "/_synapse/client/pangea/v2/instructor_invitations"
APP_BASE_URL = "https://app.example.test"


class TestTeacherInvitationE2E(BaseSynapseE2ETest):
    sink: SmtpSink
    cms: MockCmsServer
    cms_url: str

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.sink = SmtpSink().start()
        cls.addClassCleanup(cls.sink.stop)
        cls.cms = MockCmsServer()
        cls.cms_url = cls.cms.start()
        cls.addClassCleanup(cls.cms.stop)

    def _post(self, path: str, token: str, body: Dict[str, Any]) -> requests.Response:
        return requests.post(
            f"{self.server_url}{path}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=150,
        )

    def _get(self, path: str, token: str) -> requests.Response:
        return requests.get(
            f"{self.server_url}{path}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )

    def _power_levels(self, token: str, room_id: str) -> Dict[str, Any]:
        response = self._get(
            f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}"
            "/state/m.room.power_levels",
            token,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def _course(self, suffix: str):
        await self.homeserver(
            module_config={"app_base_url": APP_BASE_URL, "cms_base_url": self.cms_url},
            synapse_config_overrides={"email": self.sink.synapse_email_config()},
        )
        _, bot = await self.new_user("bot", admin=True)
        owner_id, owner = await self.new_user("owner")
        room_id = claimed_course(
            self.server_url,
            self.sink,
            APP_BASE_URL,
            bot,
            owner,
            f"owner-{suffix}+{self.tag}@school.example",
            f"e2e-teacher-course-{suffix}-{self.tag}",
            course_plan_id="plan-teacher",
        )
        return bot, owner_id, owner, room_id

    async def test_a_course_admin_invites_a_teacher_who_claims_by_the_email(
        self,
    ) -> None:
        bot, owner_id, owner, room_id = await self._course("now")
        colleague_id, colleague = await self.new_user("colleague")
        _, student = await self.new_user("student")
        colleague_email = f"colleague+{self.tag}@school.example"

        # Not a course admin: refused, and nothing is sent.
        refused = self._post(
            TEACHER_INVITATIONS_PATH,
            student,
            {"room_id": room_id, "email": colleague_email},
        )
        self.assertEqual(refused.status_code, 403, refused.text)

        invited = self._post(
            TEACHER_INVITATIONS_PATH,
            owner,
            {"room_id": room_id, "email": colleague_email},
        )
        self.assertEqual(invited.status_code, 200, invited.text)
        view = invited.json()
        self.assertEqual(
            (view["state"], view["email"], view["invited_by"]),
            ("sent", colleague_email, owner_id),
        )
        again = self._post(
            TEACHER_INVITATIONS_PATH,
            owner,
            {"room_id": room_id, "email": colleague_email},
        )
        self.assertEqual(again.status_code, 409, again.text)
        self.assertEqual(again.json()["errcode"], "ORG.PANGEA.ALREADY_INVITED")

        mail = self.sink.wait_for(colleague_email, "as a teacher")
        self.assertIsNotNone(mail)
        assert mail is not None
        text = body_text(mail)
        self.assertIn("does not use a seat", text)
        found = re.search(re.escape(APP_BASE_URL) + r"/(\w+)\?cinv=", text)
        self.assertIsNotNone(found, text)
        assert found is not None
        code = found.group(1)

        # The operator list marks it as the dashboard's, so the runner skips it.
        listed = self._get(INSTRUCTOR_INVITATIONS_PATH + "?status=prepared", bot)
        [row] = [r for r in listed.json()["invitations"] if r["room_id"] == room_id]
        self.assertEqual(row["invitation_id"], view["invitation_id"])
        status = self._get(
            f"/_synapse/client/pangea/v2/course_invitations/{view['invitation_id']}",
            bot,
        )
        self.assertEqual(status.json()["source"], "dashboard", status.text)

        claimed = self._post(KNOCK_WITH_CODE_PATH, colleague, {"access_code": code})
        self.assertEqual(claimed.status_code, 200, claimed.text)
        levels = self._power_levels(owner, room_id)
        self.assertEqual(levels["users"].get(colleague_id), 100)
        self.assertEqual(levels["users"].get(owner_id), 100)

        # Claimed: no longer waiting, and now a course admin who may invite too.
        waiting = self._get(
            f"{TEACHER_INVITATIONS_PATH}?room_id={quote(room_id, safe='')}", colleague
        )
        self.assertEqual(waiting.status_code, 200, waiting.text)
        self.assertEqual(waiting.json()["invitations"], [])

    async def test_a_scheduled_invitation_waits_and_a_withdrawn_one_never_opens(
        self,
    ) -> None:
        _, _, owner, room_id = await self._course("later")
        later_email = f"later+{self.tag}@school.example"
        send_at = int(time.time() * 1000) + 24 * 60 * 60 * 1000
        invited = self._post(
            TEACHER_INVITATIONS_PATH,
            owner,
            {"room_id": room_id, "email": later_email, "send_at_ms": send_at},
        )
        self.assertEqual(invited.status_code, 200, invited.text)
        view = invited.json()
        self.assertEqual((view["state"], view["send_at_ms"]), ("scheduled", send_at))

        listed = self._get(
            f"{TEACHER_INVITATIONS_PATH}?room_id={quote(room_id, safe='')}", owner
        )
        self.assertEqual(
            [r["invitation_id"] for r in listed.json()["invitations"]],
            [view["invitation_id"]],
        )
        withdrawn = self._post(
            TEACHER_INVITATIONS_PATH + "/withdraw",
            owner,
            {"room_id": room_id, "invitation_id": view["invitation_id"]},
        )
        self.assertEqual(withdrawn.status_code, 200, withdrawn.text)
        listed = self._get(
            f"{TEACHER_INVITATIONS_PATH}?room_id={quote(room_id, safe='')}", owner
        )
        self.assertEqual(listed.json()["invitations"], [])
        await asyncio.sleep(1)
        self.assertEqual(self.sink.messages_to(later_email), [])


if __name__ == "__main__":
    unittest.main()
