"""E2E: a real homeserver refuses a display name at the standard endpoint.

Proves the wrapper is on the path Synapse's own client API takes, which the
unit tests (a faked ProfileHandler) cannot. The mock moderation server flags
any text containing FLAGME and sends no scores, so a flagged name is refused
on the service's own verdict.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List
from urllib.parse import quote

import requests

from synapse_pangea_chat.moderation.refusal import AUTOMATED_FIELD, REASON_FIELD
from synapse_pangea_chat.name_checks.hook import NAME_REFUSED_RULE

from .base_e2e import BaseSynapseE2ETest
from .mock_moderation_server import (
    FLAG_MARKER,
    JUDGE_MARKER,
    SELF_HARM_NAME_MARKER,
    MockModerationServer,
)


class TestNameCheckE2E(BaseSynapseE2ETest):
    mock_moderation: MockModerationServer

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.mock_moderation = MockModerationServer().start()
        cls.addClassCleanup(cls.mock_moderation.stop)

    def setUp(self) -> None:
        super().setUp()
        self.mock_moderation.reset()

    async def _checked_homeserver(self, **name_checks: Any) -> None:
        await self.homeserver(
            module_config={
                "moderation": {
                    "choreo_base_url": self.mock_moderation.base_url,
                    "choreo_access_token": "syt_mock_service_token",
                },
                "name_checks": {"enabled": True, **name_checks},
            },
            # As production: the module refuses to start without it.
            synapse_config_overrides={"allow_per_room_profiles": False},
        )

    def _url(self, user_id: str) -> str:
        return (
            f"{self.server_url}/_matrix/client/v3/profile/"
            f"{quote(user_id)}/displayname"
        )

    def _set_name(self, user_id: str, token: str, name: str) -> requests.Response:
        return requests.put(
            self._url(user_id),
            json={"displayname": name},
            headers={"Authorization": f"Bearer {token}"},
        )

    def _name(self, user_id: str) -> object:
        return requests.get(self._url(user_id)).json().get("displayname")

    async def test_refused_name_is_not_saved(self) -> None:
        await self._checked_homeserver()
        user_id, token = await self.new_user("refused")
        self.assertEqual(self._set_name(user_id, token, "Ana").status_code, 200)

        response = self._set_name(user_id, token, f"{FLAG_MARKER} Bob")

        self.assertEqual(response.status_code, 403, response.text)
        body = response.json()
        self.assertEqual(body["errcode"], "M_FORBIDDEN")
        self.assertEqual(body[REASON_FIELD], NAME_REFUSED_RULE)
        self.assertIs(body[AUTOMATED_FIELD], True)
        self.assertEqual(self._name(user_id), "Ana")

    async def test_clean_name_is_checked_and_saved(self) -> None:
        await self._checked_homeserver()
        user_id, token = await self.new_user("clean")

        response = self._set_name(user_id, token, "Ana Lucía")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._name(user_id), "Ana Lucía")
        self.assertIn("Ana Lucía", self.mock_moderation.seen_texts)

    def _post(self, path: str, token: str, body: Dict[str, Any]) -> Dict[str, Any]:
        response = requests.post(
            f"{self.server_url}{path}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _course(self, token: str) -> str:
        return self._post(
            "/_matrix/client/v3/createRoom",
            token,
            {
                "visibility": "private",
                "preset": "public_chat",
                "creation_content": {"type": "m.space"},
                "initial_state": [
                    {
                        "type": "pangea.course_plan",
                        "state_key": "",
                        "content": {"uuid": "plan-1"},
                    }
                ],
            },
        )["room_id"]

    def _incidents(self, token: str, course: str) -> List[Dict[str, Any]]:
        response = requests.get(
            f"{self.server_url}/_synapse/client/pangea/v1/safety_incidents",
            params={"space_id": course},
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["incidents"]

    def _wait_for_incidents(
        self, token: str, course: str, count: int
    ) -> List[Dict[str, Any]]:
        deadline = time.monotonic() + 30.0
        seen: List[Dict[str, Any]] = []
        while time.monotonic() < deadline:
            seen = self._incidents(token, course)
            if len(seen) >= count:
                return seen
            time.sleep(0.5)
        self.fail(f"expected {count} incident(s); saw {seen}")

    async def test_a_self_harm_name_reaches_every_course_of_its_student(
        self,
    ) -> None:
        """Refused at the standard endpoint, and one incident with no chat on
        each course the student is in (synapse-pangea-chat#455)."""
        await self._checked_homeserver(record_self_harm_incidents=True)
        _teacher_id, teacher = await self.new_user("sh-teacher")
        student_id, student = await self.new_user("sh-student")
        courses = [self._course(teacher), self._course(teacher)]
        for course in courses:
            self._post(f"/_matrix/client/v3/join/{quote(course)}", student, {})
        name = f"{SELF_HARM_NAME_MARKER} Bob"

        response = self._set_name(student_id, student, name)

        self.assertEqual(response.status_code, 403, response.text)
        for course in courses:
            (incident,) = self._wait_for_incidents(teacher, course, 1)
            self.assertEqual(incident["source"], "name")
            self.assertEqual(incident["subject_id"], student_id)
            self.assertIsNone(incident["room_id"])
            self.assertIsNone(incident["event_id"])
            self.assertTrue(incident["self_harm"])
            self.assertEqual(incident["text"], name)
            self.assertEqual(incident["rule"], "refused_name_check_self_harm")

    async def test_no_record_until_configured(self) -> None:
        """Off by default: the dashboard refuses a name incident until it
        knows the kind (synapse-pangea-chat#455)."""
        await self._checked_homeserver()
        _teacher_id, teacher = await self.new_user("off-teacher")
        student_id, student = await self.new_user("off-student")
        course = self._course(teacher)
        self._post(f"/_matrix/client/v3/join/{quote(course)}", student, {})

        response = self._set_name(student_id, student, f"{SELF_HARM_NAME_MARKER} Bo")

        self.assertEqual(response.status_code, 403, response.text)
        time.sleep(2.0)
        self.assertEqual(self._incidents(teacher, course), [])

    async def test_another_refusal_records_nothing(self) -> None:
        await self._checked_homeserver(record_self_harm_incidents=True)
        _teacher_id, teacher = await self.new_user("judged-teacher")
        student_id, student = await self.new_user("judged-student")
        course = self._course(teacher)
        self._post(f"/_matrix/client/v3/join/{quote(course)}", student, {})

        response = self._set_name(student_id, student, f"{JUDGE_MARKER} Bob")

        self.assertEqual(response.status_code, 403, response.text)
        time.sleep(2.0)
        self.assertEqual(self._incidents(teacher, course), [])

    async def test_names_only_check_refuses_what_scores_pass(self) -> None:
        await self._checked_homeserver()
        user_id, token = await self.new_user("judged")
        self.assertEqual(self._set_name(user_id, token, "Ana").status_code, 200)

        response = self._set_name(user_id, token, f"{JUDGE_MARKER} Bob")

        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()[REASON_FIELD], NAME_REFUSED_RULE)
        self.assertEqual(self._name(user_id), "Ana")
        self.assertIn(
            (f"{JUDGE_MARKER} Bob", "display_name"), self.mock_moderation.seen_names
        )

    async def test_names_only_check_timeout_saves_on_the_other_checks(self) -> None:
        await self._checked_homeserver(names_check_timeout_seconds=0.5)
        user_id, token = await self.new_user("slow")
        self.mock_moderation.hold_name_checks_for(2.0)

        response = self._set_name(user_id, token, f"{JUDGE_MARKER} Bob")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._name(user_id), f"{JUDGE_MARKER} Bob")

    async def test_names_only_check_judges_a_username(self) -> None:
        await self._checked_homeserver()
        await self.new_user("erin")  # control: a clean username registers
        with self.assertRaisesRegex(AssertionError, "Rate limited"):
            await self.new_user(f"{JUDGE_MARKER.lower()}_erin")
        username = self.localpart(f"{JUDGE_MARKER.lower()}_erin")
        self.assertIn((username, "username"), self.mock_moderation.seen_names)

    async def test_name_saves_on_word_lists_during_an_outage(self) -> None:
        await self._checked_homeserver()
        user_id, token = await self.new_user("outage")
        self.mock_moderation.fail_with(503)

        response = self._set_name(user_id, token, "Bob")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._name(user_id), "Bob")

    async def test_per_room_name_becomes_the_profile_name(self) -> None:
        await self._checked_homeserver()
        user_id, token = await self.new_user("perroom")
        self.assertEqual(self._set_name(user_id, token, "Ana").status_code, 200)
        room_id = await self.create_private_room(token)
        member_url = (
            f"{self.server_url}/_matrix/client/v3/rooms/{quote(room_id)}"
            f"/state/m.room.member/{quote(user_id)}"
        )
        headers = {"Authorization": f"Bearer {token}"}

        response = requests.put(
            member_url,
            json={"membership": "join", "displayname": f"{FLAG_MARKER} Bob"},
            headers=headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        stored = requests.get(member_url, headers=headers).json()
        self.assertEqual(stored.get("displayname"), "Ana")

    async def test_sign_up_endpoint_refuses_a_username_before_any_email(
        self,
    ) -> None:
        await self._checked_homeserver()

        response = requests.post(
            f"{self.server_url}/_synapse/client/pangea/v1/register/email/requestToken",
            json={
                "username": self.localpart(f"{FLAG_MARKER.lower()}_bob"),
                "client_secret": "s3cr3t",
                "email": "user@example.com",
                "send_attempt": 1,
            },
        )

        self.assertEqual(response.status_code, 403, response.text)
        body = response.json()
        self.assertEqual(body["errcode"], "M_FORBIDDEN")
        self.assertEqual(body[REASON_FIELD], NAME_REFUSED_RULE)
        self.assertIn("username", body["error"])

    async def test_username_page_check_needs_a_sign_up_session(self) -> None:
        # The happy path needs a live SSO sign-up session, which only an OIDC
        # login creates; the unit tests cover it. This proves the route is
        # registered and will not check a name for a caller outside sign-up.
        await self._checked_homeserver()
        response = requests.get(
            f"{self.server_url}/_synapse/client/pangea/v1/username_check",
            params={"username": f"{FLAG_MARKER.lower()}_bob"},
            cookies={"username_mapping_session": "not-a-session"},
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertNotIn("allowed", response.json())
        self.assertEqual(self.mock_moderation.seen_texts, [])
        self.assertEqual(self.mock_moderation.seen_names, [])

    async def test_no_username_page_check_when_name_checks_are_off(self) -> None:
        await self.homeserver()
        response = requests.get(
            f"{self.server_url}/_synapse/client/pangea/v1/username_check",
            params={"username": "bob"},
        )
        self.assertEqual(response.status_code, 404, response.text)

    async def test_other_sign_up_routes_refuse_the_username(self) -> None:
        await self._checked_homeserver()
        # Shared-secret registration, through Synapse's own register_user,
        # which answers a refused username with its own 429.
        await self.new_user("carl")  # control: a clean username registers
        with self.assertRaisesRegex(AssertionError, "Rate limited"):
            await self.new_user(f"{FLAG_MARKER.lower()}_carl")

    async def test_refused_first_name_becomes_the_username(self) -> None:
        await self._checked_homeserver()
        admin_id, admin_token = await self.new_user("admin", admin=True)
        localpart = self.localpart("dana")
        user_id = f"@{localpart}:{admin_id.split(':', 1)[1]}"

        response = requests.put(
            f"{self.server_url}/_synapse/admin/v2/users/{quote(user_id)}",
            json={"password": "pw", "displayname": f"{FLAG_MARKER} Dana"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )

        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(self._name(user_id), localpart)
