"""A suspended student's plain text to a course admin (pangeachat/.github#1054,
``suspended_message.py``) against a real Synapse: Synapse's own suspension
refuses the student's normal send, the route sends plain text as the student
into their direct chat with the managing course's admin, a retry with the
same ``txn_id`` sends nothing new, Tier 1 moderation still refuses, and no
other chat qualifies; once reinstated the route refuses and a normal send
works."""

from __future__ import annotations

import time
from typing import Any, Dict
from urllib.parse import quote

from synapse_pangea_chat.moderation import refusal
from tests.mock_moderation_server import MockModerationServer
from tests.test_protected_courses_e2e import LIMITS, P, ProtectedE2E

ROUTE = P + "course_management/suspended_message"
NOT_ALLOWED = "ORG.PANGEA.SUSPENDED_MESSAGE_NOT_ALLOWED"


SUPPORT = "@support:my.domain.name"
TEAM = "@team:my.domain.name"


class TestSuspendedMessageE2E(ProtectedE2E):
    moderation: MockModerationServer

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.moderation = MockModerationServer().start()
        cls.addClassCleanup(cls.moderation.stop)

    def redacted(self, room: str, event_id: str, token: str) -> bool:
        event = self.ok(
            "GET",
            f"/_matrix/client/v3/rooms/{quote(room)}/event/{quote(event_id)}",
            token,
        )
        return not event.get("content")

    def dm(self, token: str, other: str, o_token: str) -> str:
        """A direct chat as the app makes one, listed in ``m.direct``."""
        room = self.ok(
            "POST",
            "/_matrix/client/v3/createRoom",
            token,
            body={
                "preset": "trusted_private_chat",
                "is_direct": True,
                "invite": [other],
            },
        )["room_id"]
        self.ok("POST", f"/_matrix/client/v3/join/{quote(room)}", o_token, body={})
        return room

    def set_direct(self, token: str, me: str, direct: Dict[str, Any]) -> None:
        self.ok(
            "PUT",
            f"/_matrix/client/v3/user/{quote(me)}/account_data/m.direct",
            token,
            body=direct,
        )

    def write(self, token: str, room: str, body: str, txn: str) -> Any:
        return self.call(
            "POST", ROUTE, token, body={"room_id": room, "body": body, "txn_id": txn}
        )

    def normal_send(self, room: str, token: str) -> Any:
        return self.call(
            "PUT",
            f"/_matrix/client/v3/rooms/{quote(room)}/send/m.room.message"
            f"/t{time.monotonic_ns()}",
            token,
            body={"msgtype": "m.text", "body": "hi"},
        )

    def messages(self, room: str, token: str) -> Any:
        return self.ok(
            "GET",
            f"/_matrix/client/v3/rooms/{quote(room)}/messages",
            token,
            params={"dir": "b", "limit": "50"},
        )["chunk"]

    async def test_suspended_student_writes_to_the_course_admin(self) -> None:
        await self.homeserver(
            module_config={
                **self.config(),
                "moderation": {
                    "tier1_enabled": True,
                    "tier2_enabled": True,
                    "choreo_base_url": self.moderation.base_url,
                    "choreo_access_token": "syt_mock_service_token",
                    "exempt_user_id_globs": [SUPPORT],
                },
                "support_bot": {"user_id": SUPPORT, "team_user_id": TEAM},
                "protected_courses_always_reachable": [SUPPORT],
                "course_management_suspended_message_requests_per_burst": 100,
            },
            synapse_config_overrides=LIMITS,
        )
        teacher, t_token = await self.teacher()
        student, s_token = await self.new_user("student")
        mate, m_token = await self.new_user("mate")
        _, support_token = await self._register_localpart("support", "pw", False)
        _, team_token = await self._register_localpart("team", "pw", False)
        server = teacher.split(":", 1)[1]
        # The direct chats exist before the student is managed, as the app
        # would have made them.
        with_admin = self.dm(s_token, teacher, t_token)
        with_mate = self.dm(s_token, mate, m_token)
        with_support = self.dm(s_token, SUPPORT, support_token)
        self.set_direct(
            s_token,
            student,
            {teacher: [with_admin], mate: [with_mate], SUPPORT: [with_support]},
        )
        course = self.course(t_token)
        chat = self.chat(course, t_token, server)
        self.ok(
            "POST",
            P + "course_management/set",
            t_token,
            body={"room_id": course, "protected": True},
        )
        self.invite_and_join(course, t_token, student, s_token)
        self.ok("POST", f"/_matrix/client/v3/join/{quote(chat)}", s_token, body={})
        for _ in range(100):
            members = self.ok(
                "GET",
                P + "course_management/members",
                t_token,
                params={"room_id": course},
            )["members"]
            if [m["status"] for m in members if m["user_id"] == student] == ["managed"]:
                break
            time.sleep(0.1)
        else:
            self.fail("the student was never managed")

        # Not suspended: the route sends nothing.
        not_suspended = self.write(s_token, with_admin, "hello", "t0")
        self.assertEqual(not_suspended.status_code, 409, not_suspended.text)

        self.ok(
            "POST",
            P + "course_management/suspend",
            t_token,
            body={"room_id": course, "user_id": student, "suspended": True},
        )
        refused = self.normal_send(with_admin, s_token)
        self.assertEqual(refused.status_code, 403, refused.text)
        self.assertEqual(refused.json()["errcode"], "M_USER_SUSPENDED")

        sent = self.write(s_token, with_admin, "<b>Why am I paused?</b>", "t1")
        self.assertEqual(sent.status_code, 200, sent.text)
        event_id = sent.json()["event_id"]
        again = self.write(s_token, with_admin, "<b>Why am I paused?</b>", "t1")
        self.assertEqual(again.json(), {"event_id": event_id})
        mine = [
            e
            for e in self.messages(with_admin, t_token)
            if e["type"] == "m.room.message"
        ]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["event_id"], event_id)
        self.assertEqual(mine[0]["sender"], student)
        self.assertEqual(
            mine[0]["content"],
            {"msgtype": "m.text", "body": "<b>Why am I paused?</b>"},
        )

        # Tier 1 moderation still refuses, with its own reason.
        blocked = self.write(s_token, with_admin, "text me at 415-555-2671", "t2")
        self.assertEqual(blocked.status_code, 403, blocked.text)
        self.assertEqual(blocked.json()["errcode"], "M_FORBIDDEN")
        self.assertIs(blocked.json().get(refusal.AUTOMATED_FIELD), True)

        # Tier 2 still checks it after it is stored, and removes it.
        flagged = self.write(s_token, with_admin, "FLAGME you are awful", "t4")
        self.assertEqual(flagged.status_code, 200, flagged.text)
        for _ in range(120):
            if self.redacted(with_admin, flagged.json()["event_id"], t_token):
                break
            time.sleep(0.5)
        else:
            self.fail("Tier 2 never removed the flagged message")

        # A classmate's direct chat, a course chat and the course itself
        # are not chats a paused account may write in.
        for room in (with_mate, chat, course):
            other = self.write(s_token, room, "hi", f"t-{room}")
            self.assertEqual(other.status_code, 403, other.text)
            self.assertEqual(other.json()["errcode"], NOT_ALLOWED)

        # Support brings the team into its chat: the student still writes there,
        # and not once anybody else is in it.
        def invite(user_id: str) -> None:
            self.ok(
                "POST",
                f"/_matrix/client/v3/rooms/{quote(with_support)}/invite",
                support_token,
                body={"user_id": user_id},
            )

        def write_to_support(txn: str) -> int:
            return int(self.write(s_token, with_support, "hi", txn).status_code)

        self.assertEqual(write_to_support("s1"), 200)
        invite(TEAM)
        self.assertEqual(write_to_support("s2"), 200)
        self.ok(
            "POST",
            f"/_matrix/client/v3/join/{quote(with_support)}",
            team_token,
            body={},
        )
        self.assertEqual(write_to_support("s3"), 200)
        invite(teacher)
        self.assertEqual(write_to_support("s4"), 403)

        # Reinstated: the route refuses and the normal send works.
        self.ok(
            "POST",
            P + "course_management/suspend",
            t_token,
            body={"room_id": course, "user_id": student, "suspended": False},
        )
        self.assertEqual(self.write(s_token, with_admin, "hi", "t3").status_code, 409)
        self.assertEqual(self.normal_send(with_admin, s_token).status_code, 200)
