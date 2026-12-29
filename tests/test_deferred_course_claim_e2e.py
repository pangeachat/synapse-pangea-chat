"""Real Synapse/Postgres/SMTP coverage of roomless invitations and recovery."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import psycopg2
import requests

from synapse_pangea_chat.email_invite.course_space_defaults import (
    COURSE_OWNER_POWER_LEVEL,
)
from tests.base_e2e import BaseSynapseE2ETest
from tests.mock_cms_server import MockCmsServer
from tests.smtp_sink import SmtpSink, body_text

PREFIX = "/_synapse/client/pangea/"
APP = "https://app.example.test"


class TestDeferredCourseClaimE2E(BaseSynapseE2ETest):
    sink: SmtpSink
    cms: MockCmsServer
    cms_url: str

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.sink = SmtpSink().start()
        cls.addClassCleanup(cls.sink.stop)
        # A claimed course takes a new quest only once that quest's Can-Do
        # list is built (set-course-plan), so the quests it moves to must be
        # readable. Each has no Can-Dos, so its list is built from the quest
        # alone.
        cls.cms = MockCmsServer()
        cls.cms_url = cls.cms.start()
        cls.addClassCleanup(cls.cms.stop)
        for quest in ("quest-starter", "quest-tailored", "quest-final"):
            cls.cms.seed_quest(
                {
                    "id": quest,
                    "req": {"target_language": "es"},
                    "res": {"learning_objective_sequence": []},
                }
            )

    def request(self, method, path, token, body=None):
        return requests.request(
            method,
            self.server_url + path,
            json=body,
            headers={"Authorization": "Bearer " + token},
            timeout=30,
        )

    def post(self, path, token, body):
        return self.request("POST", PREFIX + path, token, body)

    def hint(self, ident, code):
        """What the claim link shows, read as the app does it: signed out."""
        return requests.post(
            self.server_url + PREFIX + "v1/course_invitations/hint",
            json={"invitation_id": ident, "access_code": code},
            timeout=30,
        )

    def state(self, token, room, kind):
        r = self.request(
            "GET",
            "/_matrix/client/v3/rooms/" + quote(room, safe="") + "/state/" + kind,
            token,
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    async def test_roomless_claim_replay_recovery_and_instructor_grant(self):
        email = f"requester+{self.tag}@school.example"
        race_email = f"race+{self.tag}@school.example"
        await self.homeserver(
            module_config={"app_base_url": APP, "cms_base_url": self.cms_url},
            synapse_config_overrides={"email": self.sink.synapse_email_config()},
        )
        tokens = {}
        users = {}
        for name in ("operator", "teacher", "student"):
            users[name], tokens[name] = await self.new_user(
                name, admin=name == "operator"
            )
        op, teacher, student = (tokens[n] for n in ("operator", "teacher", "student"))
        body = {
            "request_key": f"request-1-{self.tag}",
            "teacher_email": email,
            "course_plan_id": "quest-fixture",
            "title": "Prepared course",
            "target_language": "es",
        }
        denied = self.post("v2/create_course_space", teacher, body)
        self.assertEqual(denied.status_code, 403, denied.text)
        prepared = self.post("v2/create_course_space", op, body)
        self.assertEqual(prepared.status_code, 200, prepared.text)
        result = prepared.json()
        ident = result["invitation_id"]
        self.assertEqual(result["status"], "prepared")
        self.assertIsNone(result["room_id"])
        self.assertEqual(result["delivery_outcome"], "accepted")
        self.assertNotIn(email, prepared.text)
        ready = self.sink.wait_for(email, "Your course is ready")
        self.assertIsNotNone(ready)
        code = re.search(re.escape(APP) + r"/([a-zA-Z0-9]{7})", body_text(ready)).group(
            1
        )
        self.assertNotIn(code, prepared.text)
        repeated = self.post("v2/create_course_space", op, body)
        self.assertEqual(repeated.json()["invitation_id"], ident)
        self.assertEqual(len(self.sink.messages_to(email)), 1)
        conflict = self.post("v2/create_course_space", op, {**body, "title": "Changed"})
        self.assertEqual(conflict.status_code, 409, conflict.text)
        preview = self.post("v1/preview_with_code", teacher, {"access_code": code})
        self.assertEqual(preview.status_code, 409, preview.text)
        self.assertEqual(preview.json()["errcode"], "ORG.PANGEA.COURSE_NOT_CREATED")
        status_path = PREFIX + "v2/course_invitations/" + ident
        self.assertEqual(
            self.request("GET", status_path, op).json()["status"], "prepared"
        )
        self.assertEqual(self.request("GET", status_path, student).status_code, 403)
        # The course's one link, read by an administrator to give by hand: the link
        # the first email carried, the same at every read, and no email is sent.
        self.assertEqual(
            self.request("GET", status_path + "/link", student).status_code, 403
        )
        link = self.request("GET", status_path + "/link", op)
        self.assertEqual(link.status_code, 200, link.text)
        self.assertEqual(
            link.json(),
            {"invitation_id": ident, "claim_url": f"{APP}/{code}?cinv={ident}"},
        )
        self.assertIn(link.json()["claim_url"], body_text(ready))
        self.assertEqual(link.headers["Cache-Control"], "no-store")
        self.assertEqual(
            self.request("GET", status_path + "/link", op).json(), link.json()
        )
        self.assertEqual(
            self.request("POST", status_path + "/link", op, {}).status_code, 405
        )
        self.assertEqual(
            self.request("GET", status_path + "/other", op).status_code, 404
        )
        self.assertEqual(len(self.sink.messages_to(email)), 1)
        # Signed out, both halves of the link read the course's name and the
        # requested address; a wrong half reads nothing.
        hint = self.hint(ident, code)
        self.assertEqual(hint.status_code, 200, hint.text)
        self.assertEqual(
            hint.json(), {"course_name": "Prepared course", "invited_email": email}
        )
        self.assertEqual(self.hint(ident, "wr0ngcd").status_code, 404)
        # Postgres refuses a NUL byte, so it must not get that far.
        self.assertEqual(self.hint("\x00", code).status_code, 404)
        self.assertNotIn(code, "\n".join(self.server_log()))
        reminder = self.post(
            "v2/send_course_claim_reminder",
            op,
            {
                "invitation_id": ident,
                "subject": "Invitation reminder",
                "body": "Your prepared course awaits.",
                "cta_label": "Claim course",
                # What an older caller sends for the email at the claim is ignored,
                # whatever its shape: that email's words are the CMS's.
                "claimed_email": {
                    "subject": "Your class link is ready",
                    "html": "<p>{{cta_url}}</p>",
                    "text": "{{class_url}}",
                },
            },
        )
        self.assertEqual(reminder.status_code, 200, reminder.text)
        message = self.sink.wait_for(email, "Invitation reminder")
        new_code = re.search(
            re.escape(APP) + r"/([a-zA-Z0-9]{7})", body_text(message)
        ).group(1)
        # A reminder carries the same link as the first email.
        self.assertEqual(code, new_code)
        self.cms.seed_engagement_copy(
            "course_invite/class_link",
            {
                "subject": "Get set for {course_title}",
                "html": '<p>{course_title} is yours, from the CMS.</p>\n<div class="cta-block"><a href="{cta_url}">Open dashboard</a></div>\n<p><a href="{cta2_url}">Book a call</a></p>',
                "text": "{course_title} is yours, from the CMS.\n\nOpen dashboard: {cta_url}\n\nBook a call: {cta2_url}",
            },
        )
        self.addCleanup(self.cms.seed_engagement_copy, "course_invite/class_link", None)
        asks_before = len(self.cms.engagement_copy_asks())
        # Neither the operator nor a conversational bot is a member.
        claimed = self.post("v1/knock_with_code", teacher, {"access_code": code})
        self.assertEqual(claimed.status_code, 200, claimed.text)
        room = claimed.json()["already_joined"][0]
        self.assertEqual(claimed.json()["rooms"], [])
        members = self.request(
            "GET",
            "/_matrix/client/v3/rooms/" + quote(room, safe="") + "/joined_members",
            teacher,
        ).json()["joined"]
        self.assertEqual(set(members), {users["teacher"]})
        self.assertEqual(
            self.state(teacher, room, "m.room.power_levels")["users"][users["teacher"]],
            COURSE_OWNER_POWER_LEVEL,
        )
        self.assertEqual(
            self.state(teacher, room, "pangea.course_plan"),
            {"uuid": "quest-fixture", "l2": "es"},
        )
        self.assertTrue(
            self.state(teacher, room, "pangea.course_settings")[
                "require_analytics_access"
            ]
        )
        # The email at the claim is the copy published in the CMS at that moment,
        # with the module's signed links, and no class link or code.
        claimed_mail = self.sink.wait_for(email, "Get set for Prepared course")
        self.assertIsNotNone(claimed_mail)
        claimed_body = body_text(claimed_mail)
        self.assertIn("Prepared course is yours, from the CMS.", claimed_body)
        self.assertIn("/_synapse/client/pangea/v1/n?t=", claimed_body)
        class_code = self.state(teacher, room, "m.room.join_rules")["access_code"]
        self.assertNotIn(class_code, claimed_body)
        self.assertNotIn("{cta", claimed_body)
        self.assertNotIn("Your class link is ready", claimed_body)
        self.assertEqual(len(self.cms.engagement_copy_asks()), asks_before + 1)
        # The read runs in the notice's background send: it must leave no logging
        # context behind and log no failure of its own.
        log = "\n".join(self.server_log())
        self.assertNotIn("Expected logging context", log)
        self.assertNotIn("Claim email copy", log)
        self.assertNotIn("Failed to send the claim notice", log)
        for link in (code, new_code):
            replay = self.post("v1/knock_with_code", teacher, {"access_code": link})
            self.assertEqual(replay.json()["already_joined"], [room])
            stolen = self.post("v1/knock_with_code", student, {"access_code": link})
            self.assertEqual(stolen.status_code, 404, stolen.text)
        self.assertEqual(len(self.sink.messages_to(email)), 3)
        # A claimed course has no link to give, and its old link shows nothing.
        self.assertEqual(
            self.request("GET", status_path + "/link", op).status_code, 409
        )
        claimed_hint = self.hint(ident, code)
        self.assertEqual(claimed_hint.status_code, 404, claimed_hint.text)
        self.assertNotIn(email, claimed_hint.text)
        self.assertEqual(
            self.post(
                "v1/preview_with_code", teacher, {"access_code": code}
            ).status_code,
            200,
        )
        self.assertEqual(
            self.post(
                "v1/preview_with_code", student, {"access_code": code}
            ).status_code,
            404,
        )
        # Simulate loss of the post-create association/completion write.
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM pangea_course_claim WHERE room_id = %s", (room,))
            cur.execute(
                "UPDATE pangea_course_invitation SET status = 'provisioning', room_id = NULL, completed_at_ms = NULL WHERE invitation_id = %s",
                (ident,),
            )
        recovered = self.post("v1/knock_with_code", teacher, {"access_code": code})
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["already_joined"], [room])
        # Current client's join after already_joined remains idempotent.
        joined = self.request(
            "POST",
            "/_matrix/client/v3/rooms/" + quote(room, safe="") + "/join",
            teacher,
            {},
        )
        self.assertEqual(joined.status_code, 200, joined.text)
        join_rules = self.state(teacher, room, "m.room.join_rules")
        student_invite = self.post(
            "v1/knock_with_code",
            student,
            {"access_code": join_rules["access_code"]},
        )
        self.assertEqual(student_invite.status_code, 200, student_invite.text)
        joined = self.request(
            "POST",
            "/_matrix/client/v3/rooms/" + quote(room, safe="") + "/join",
            student,
            {},
        )
        self.assertEqual(joined.status_code, 200, joined.text)
        rules_path = (
            "/_matrix/client/v3/rooms/"
            + quote(room, safe="")
            + "/state/m.room.join_rules"
        )
        grant = self.request(
            "PUT",
            rules_path,
            teacher,
            {**join_rules, "admin_access_code": "c0teach"},
        )
        self.assertEqual(grant.status_code, 200, grant.text)
        grant = self.post("v1/knock_with_code", student, {"access_code": "c0teach"})
        self.assertEqual(grant.status_code, 200, grant.text)
        self.assertEqual(grant.json()["already_joined"], [room])
        power = self.state(teacher, room, "m.room.power_levels")
        self.assertEqual(power["users"][users["student"]], 100)
        # Demotion must beat completed replay and partial recovery.
        power["users"][users["teacher"]] = 0
        demote = self.request(
            "PUT",
            "/_matrix/client/v3/rooms/"
            + quote(room, safe="")
            + "/state/m.room.power_levels",
            teacher,
            power,
        )
        self.assertEqual(demote.status_code, 200, demote.text)
        self.assertEqual(
            self.post("v1/knock_with_code", teacher, {"access_code": code}).status_code,
            404,
        )
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE pangea_course_invitation SET status = 'provisioning' WHERE invitation_id = %s",
                (ident,),
            )
        partial = self.post("v1/knock_with_code", teacher, {"access_code": code})
        self.assertEqual(partial.status_code, 503, partial.text)
        self.assertEqual(
            self.state(student, room, "m.room.power_levels")["users"][users["teacher"]],
            0,
        )
        revoke = self.request("DELETE", status_path, op)
        self.assertEqual(revoke.status_code, 200, revoke.text)
        self.assertEqual(
            self.post("v1/knock_with_code", teacher, {"access_code": code}).status_code,
            404,
        )
        # Two accounts race over a new preparation: only one room/winner.
        other = self.post(
            "v2/create_course_space",
            op,
            {
                **body,
                "request_key": f"race-{self.tag}",
                "teacher_email": race_email,
            },
        )
        self.assertEqual(other.status_code, 200, other.text)
        race_mail = self.sink.wait_for(race_email, "Your course is ready")
        race_code = re.search(
            re.escape(APP) + r"/([a-zA-Z0-9]{7})", body_text(race_mail)
        ).group(1)
        with ThreadPoolExecutor(2) as pool:
            futures = [
                pool.submit(
                    self.post,
                    "v1/knock_with_code",
                    tok,
                    {"access_code": race_code},
                )
                for tok in (teacher, student)
            ]
            responses = [f.result() for f in futures]
        self.assertEqual(
            sorted(r.status_code for r in responses),
            [200, 404],
            [r.text for r in responses],
        )
        race_status = self.request(
            "GET",
            PREFIX + "v2/course_invitations/" + other.json()["invitation_id"],
            op,
        )
        self.assertEqual(race_status.json()["status"], "completed")
        self.assertNotEqual(race_status.json()["room_id"], room)
        self.assertNotIn(email, json.dumps(self.state(student, room, "m.room.create")))

    async def test_course_plan_replacement_before_and_after_the_claim(self):
        """create-course-space.instructions.md, "Replacing the course plan"."""
        email = f"replace+{self.tag}@school.example"
        await self.homeserver(
            module_config={"app_base_url": APP, "cms_base_url": self.cms_url},
            synapse_config_overrides={"email": self.sink.synapse_email_config()},
        )
        users, tokens = {}, {}
        for name in ("operator", "teacher"):
            users[name], tokens[name] = await self.new_user(
                name, admin=name == "operator"
            )
        op, teacher = tokens["operator"], tokens["teacher"]
        prepared = self.post(
            "v2/create_course_space",
            op,
            {
                "request_key": f"replace-{self.tag}",
                "teacher_email": email,
                "course_plan_id": "quest-starter",
                "title": "Starter course",
                "description": "Starter text",
                "target_language": "es",
            },
        )
        self.assertEqual(prepared.status_code, 200, prepared.text)
        ident = prepared.json()["invitation_id"]
        self.assertEqual(prepared.json()["course_plan_id"], "quest-starter")
        ready = self.sink.wait_for(email, "Your course is ready")
        code = re.search(re.escape(APP) + r"/([a-zA-Z0-9]{7})", body_text(ready)).group(
            1
        )
        path = "v2/course_invitations/" + ident

        def replacement(quest, expected, title, **extra):
            return {
                "course_plan_id": quest,
                "expected_course_plan_id": expected,
                "title": title,
                "description": title + " text",
                **extra,
            }

        tailored = replacement("quest-tailored", "quest-starter", "Tailored course")
        self.assertEqual(self.post(path, teacher, tailored).status_code, 403)
        wrong = self.post(
            path, op, {**tailored, "expected_course_plan_id": "quest-other"}
        )
        self.assertEqual(wrong.status_code, 409, wrong.text)
        self.assertEqual(wrong.json()["current_course_plan_id"], "quest-starter")
        dry = self.post(path, op, {**tailored, "dry_run": True})
        self.assertEqual(dry.status_code, 200, dry.text)
        self.assertEqual(dry.json()["course_plan_id"], "quest-starter")

        before = self.post(path, op, tailored)
        self.assertEqual(before.status_code, 200, before.text)
        self.assertEqual(before.json()["course_plan_id"], "quest-tailored")
        self.assertEqual(before.json()["status"], "prepared")

        # The link already in the teacher's inbox claims the replaced course.
        claimed = self.post("v1/knock_with_code", teacher, {"access_code": code})
        self.assertEqual(claimed.status_code, 200, claimed.text)
        room = claimed.json()["already_joined"][0]
        self.assertEqual(
            self.state(teacher, room, "pangea.course_plan"),
            {"uuid": "quest-tailored", "l2": "es"},
        )
        self.assertEqual(
            self.state(teacher, room, "m.room.name")["name"], "Tailored course"
        )
        self.assertEqual(
            self.state(teacher, room, "m.room.topic")["topic"], "Tailored course text"
        )

        # A quest whose Can-Do list cannot be built is refused with the reason,
        # and the room keeps its quest.
        unbuilt = self.post(
            path, op, replacement("quest-missing", "quest-tailored", "Missing course")
        )
        self.assertEqual(unbuilt.status_code, 422, unbuilt.text)
        self.assertEqual(unbuilt.json()["code"], "quest_not_found")
        self.assertEqual(
            self.state(teacher, room, "pangea.course_plan")["uuid"], "quest-tailored"
        )

        # After the claim the room is rewritten, sent as its instructor.
        after = self.post(
            path, op, replacement("quest-final", "quest-tailored", "Final course")
        )
        self.assertEqual(after.status_code, 200, after.text)
        self.assertEqual(
            after.json()["replacement"]["room"]["sender"], users["teacher"]
        )
        self.assertEqual(
            self.state(teacher, room, "pangea.course_plan")["uuid"], "quest-final"
        )
        self.assertEqual(
            self.state(teacher, room, "m.room.name")["name"], "Final course"
        )

        # A stale expectation is refused by the room, and nothing is recorded.
        stale = self.post(
            path, op, replacement("quest-x", "quest-tailored", "Stale course")
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["current_quest_id"], "quest-final")
        status = self.request("GET", PREFIX + path, op).json()
        self.assertEqual(status["course_plan_id"], "quest-final")
        self.assertEqual(
            [
                (r["previous_course_plan_id"], r["course_plan_id"])
                for r in status["replacements"]
            ],
            [("quest-starter", "quest-tailored"), ("quest-tailored", "quest-final")],
        )
        self.assertNotIn(email, json.dumps(status))
