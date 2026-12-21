"""E2E: a course admin invites a fellow teacher from the dashboard's Add
teachers, through a real Synapse and its mail path (email_invite/
teacher_invitations.py; knock-with-code.instructions.md, "Codes, share kit and
existing courses").

The invitation is emailed by the module itself, with the course admin's own
token; the invitee claims with the code in the email and becomes a course
admin; the operator list says the dashboard sent it, so the engagement runner
leaves it alone. An account that already holds the invited address verified
becomes a course admin by signing in. A scheduled one is emailed once, by the
module's own looping call, and not before its time; a withdrawn one no longer
opens, by its link or by the address.
"""

import asyncio
import re
import time
import unittest
from typing import Any, Dict
from urllib.parse import quote

import requests

from synapse_pangea_chat.email_invite.course_space_defaults import (
    COURSE_OWNER_POWER_LEVEL,
)
from synapse_pangea_chat.email_invite.teacher_invitations import TICK_SECONDS
from tests.base_e2e import BaseSynapseE2ETest
from tests.mock_cms_server import MockCmsServer
from tests.requested_course import claimed_course
from tests.smtp_sink import SmtpSink, body_text

KNOCK_WITH_CODE_PATH = "/_synapse/client/pangea/v1/knock_with_code"
TEACHER_INVITATIONS_PATH = "/_synapse/client/pangea/v2/course_teacher_invitations"
INSTRUCTOR_INVITATIONS_PATH = "/_synapse/client/pangea/v2/instructor_invitations"
APP_BASE_URL = "https://app.example.test"
PASSWORD = "123123123"
SUBJECT = "as a teacher"


class TeacherInvitationCase(BaseSynapseE2ETest):
    """What the classes share; it has no tests of its own. The scheduled class
    waits on real ticks of the module's looping call, so it has a homeserver
    (and a measured CI cost, scripts/select_tests.py) of its own."""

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

    def _waiting(self, token: str, room_id: str) -> Any:
        response = self._get(
            f"{TEACHER_INVITATIONS_PATH}?room_id={quote(room_id, safe='')}", token
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["invitations"]

    def _joined_rooms(self, token: str) -> Any:
        response = self._get("/_matrix/client/v3/joined_rooms", token)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["joined_rooms"]

    def _verify_address(self, bot: str, user_id: str, email: str) -> None:
        """Give the account ``email`` as a verified address, as Synapse holds
        one after email sign-up or adding it in the app."""
        added = requests.put(
            f"{self.server_url}/_synapse/admin/v2/users/{quote(user_id, safe='')}",
            json={"threepids": [{"medium": "email", "address": email}]},
            headers={"Authorization": f"Bearer {bot}"},
            timeout=60,
        )
        self.assertEqual(added.status_code, 200, added.text)


class TestTeacherInvitationE2E(TeacherInvitationCase):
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

        # The runner's list leaves it out, so the runner never emails it; asked
        # for every source, the list shows it as the dashboard's.
        listed = self._get(INSTRUCTOR_INVITATIONS_PATH + "?status=prepared", bot)
        self.assertEqual(
            [r for r in listed.json()["invitations"] if r["room_id"] == room_id], []
        )
        listed = self._get(
            INSTRUCTOR_INVITATIONS_PATH + "?status=prepared&source=all", bot
        )
        [row] = [r for r in listed.json()["invitations"] if r["room_id"] == room_id]
        self.assertEqual(row["invitation_id"], view["invitation_id"])
        self.assertEqual(row["source"], "dashboard")
        status = self._get(
            f"/_synapse/client/pangea/v2/course_invitations/{view['invitation_id']}",
            bot,
        )
        self.assertEqual(status.json()["source"], "dashboard", status.text)

        claimed = self._post(KNOCK_WITH_CODE_PATH, colleague, {"access_code": code})
        self.assertEqual(claimed.status_code, 200, claimed.text)
        levels = self._power_levels(owner, room_id)
        self.assertEqual(levels["users"].get(colleague_id), 100)
        self.assertEqual(levels["users"].get(owner_id), COURSE_OWNER_POWER_LEVEL)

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

    async def test_an_account_with_the_address_verified_claims_by_signing_in(
        self,
    ) -> None:
        bot, owner_id, owner, room_id = await self._course("signin")
        colleague_email = f"signin+{self.tag}@school.example"
        colleague_id, _ = await self.new_user("signin", password=PASSWORD)
        # Verified before any invitation exists, so adding it claims nothing.
        self._verify_address(bot, colleague_id, colleague_email)

        invited = self._post(
            TEACHER_INVITATIONS_PATH,
            owner,
            {"room_id": room_id, "email": colleague_email},
        )
        self.assertEqual(invited.status_code, 200, invited.text)
        ident = invited.json()["invitation_id"]
        self.assertEqual(invited.json()["state"], "sent", invited.text)
        self.assertEqual(
            [r["invitation_id"] for r in self._waiting(owner, room_id)], [ident]
        )
        self.assertNotIn(colleague_id, self._power_levels(owner, room_id)["users"])

        # Signing in claims it, without the link.
        _, colleague = await self.login_user(self.localpart("signin"), PASSWORD)
        self.assertIn(room_id, self._joined_rooms(colleague))
        levels = self._power_levels(colleague, room_id)
        self.assertEqual(levels["users"].get(colleague_id), 100)
        self.assertEqual(levels["users"].get(owner_id), COURSE_OWNER_POWER_LEVEL)
        status = self._get(
            f"/_synapse/client/pangea/v2/course_invitations/{ident}", bot
        )
        self.assertEqual(
            (status.json()["status"], status.json()["claimant"]),
            ("completed", colleague_id),
            status.text,
        )
        # No longer waiting, and the new course admin may read the list too.
        self.assertEqual(self._waiting(owner, room_id), [])
        self.assertEqual(self._waiting(colleague, room_id), [])

    async def test_a_withdrawn_invitation_opens_neither_by_link_nor_by_address(
        self,
    ) -> None:
        bot, owner_id, owner, room_id = await self._course("withdrawn")
        colleague_email = f"withdrawn+{self.tag}@school.example"
        colleague_id, colleague = await self.new_user("withdrawn", password=PASSWORD)
        self._verify_address(bot, colleague_id, colleague_email)

        invited = self._post(
            TEACHER_INVITATIONS_PATH,
            owner,
            {"room_id": room_id, "email": colleague_email},
        )
        self.assertEqual(invited.status_code, 200, invited.text)
        ident = invited.json()["invitation_id"]
        mail = self.sink.wait_for(colleague_email, SUBJECT)
        self.assertIsNotNone(mail)
        assert mail is not None
        found = re.search(re.escape(APP_BASE_URL) + r"/(\w+)\?cinv=", body_text(mail))
        self.assertIsNotNone(found, body_text(mail))
        assert found is not None
        code = found.group(1)

        withdrawn = self._post(
            TEACHER_INVITATIONS_PATH + "/withdraw",
            owner,
            {"room_id": room_id, "invitation_id": ident},
        )
        self.assertEqual(withdrawn.status_code, 200, withdrawn.text)
        self.assertEqual(withdrawn.json()["status"], "revoked")
        self.assertEqual(self._waiting(owner, room_id), [])

        # The emailed link is spent, as for an unknown code.
        by_link = self._post(KNOCK_WITH_CODE_PATH, colleague, {"access_code": code})
        self.assertEqual(by_link.status_code, 404, by_link.text)
        self.assertEqual(by_link.json()["errcode"], "ORG.PANGEA.CODE_NOT_FOUND")

        # Signing in with the address verified claims nothing either.
        _, colleague = await self.login_user(self.localpart("withdrawn"), PASSWORD)
        self.assertNotIn(room_id, self._joined_rooms(colleague))
        levels = self._power_levels(owner, room_id)
        self.assertNotIn(colleague_id, levels["users"])
        self.assertEqual(levels["users"].get(owner_id), COURSE_OWNER_POWER_LEVEL)
        status = self._get(
            f"/_synapse/client/pangea/v2/course_invitations/{ident}", bot
        )
        self.assertEqual(status.json()["status"], "revoked", status.text)
        # A second withdraw finds nothing waiting.
        again = self._post(
            TEACHER_INVITATIONS_PATH + "/withdraw",
            owner,
            {"room_id": room_id, "invitation_id": ident},
        )
        self.assertEqual(again.status_code, 404, again.text)


class TestScheduledTeacherInvitationE2E(TeacherInvitationCase):
    """Waits on real ticks of the module's looping call (TICK_SECONDS apart),
    as the scheduled student invitations' E2E does."""

    async def test_a_scheduled_invitation_is_emailed_once_and_not_before_its_time(
        self,
    ) -> None:
        _, _, owner, room_id = await self._course("scheduled")
        marker_email = f"marker+{self.tag}@school.example"
        later_email = f"scheduled+{self.tag}@school.example"

        # A row due at once shows when the looping call ticks.
        marker = self._post(
            TEACHER_INVITATIONS_PATH,
            owner,
            {
                "room_id": room_id,
                "email": marker_email,
                "send_at_ms": int(time.time() * 1000) + 2000,
            },
        )
        self.assertEqual(marker.status_code, 200, marker.text)
        self.assertEqual(marker.json()["state"], "scheduled")
        self.assertEqual(self.sink.messages_to(marker_email), [])
        self.assertIsNotNone(
            self.sink.wait_for(marker_email, SUBJECT, timeout=TICK_SECONDS + 30)
        )
        ticked = time.time()

        # Due between the next tick and the one after it.
        send_at = int((ticked + TICK_SECONDS + 20) * 1000)
        invited = self._post(
            TEACHER_INVITATIONS_PATH,
            owner,
            {"room_id": room_id, "email": later_email, "send_at_ms": send_at},
        )
        self.assertEqual(invited.status_code, 200, invited.text)
        ident = invited.json()["invitation_id"]
        self.assertEqual(
            (invited.json()["state"], invited.json()["send_at_ms"]),
            ("scheduled", send_at),
        )

        # The next tick runs before its time: nothing is sent, and it still waits.
        time.sleep(max(0.0, ticked + TICK_SECONDS + 10 - time.time()))
        self.assertLess(time.time() * 1000, send_at)
        self.assertEqual(self.sink.messages_to(later_email), [])
        [row] = [
            r for r in self._waiting(owner, room_id) if r["invitation_id"] == ident
        ]
        self.assertEqual((row["state"], row["send_at_ms"]), ("scheduled", send_at))

        # The tick after its time sends it.
        mail = self.sink.wait_for(later_email, SUBJECT, timeout=TICK_SECONDS + 30)
        self.assertIsNotNone(mail)
        assert mail is not None
        self.assertGreaterEqual(time.time() * 1000, send_at)
        self.assertIn("?cinv=", body_text(mail))
        [row] = [
            r for r in self._waiting(owner, room_id) if r["invitation_id"] == ident
        ]
        self.assertEqual((row["state"], row["send_at_ms"]), ("sent", None))

        # One more real tick: neither goes twice.
        time.sleep(TICK_SECONDS + 5)
        self.assertEqual(len(self.sink.messages_to(later_email)), 1)
        self.assertEqual(len(self.sink.messages_to(marker_email)), 1)


if __name__ == "__main__":
    unittest.main()
