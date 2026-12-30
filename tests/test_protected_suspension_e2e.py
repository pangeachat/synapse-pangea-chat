"""Suspending a managed student's account (pangeachat/.github#1054) against a
real Synapse: the course admin's route sets Synapse's own suspension, which
stops the student sending, joining, inviting, starting a chat and changing
their profile, and leaves leaving, reading and reporting; only the managing
course's admin may; the student and the roster read it; reinstating and
graduation end it."""

from __future__ import annotations

import time
from typing import Any, Callable, Dict
from urllib.parse import quote

from tests.test_protected_courses_e2e import LIMITS, P, ProtectedE2E

SUSPENDED = "M_USER_SUSPENDED"


class TestSuspensionE2E(ProtectedE2E):
    def send(self, room: str, token: str) -> Any:
        return self.call(
            "PUT",
            f"/_matrix/client/v3/rooms/{quote(room)}/send/m.room.message"
            f"/t{time.monotonic_ns()}",
            token,
            body={"msgtype": "m.text", "body": "hi"},
        )

    def join(self, room: str, token: str) -> Any:
        return self.call(
            "POST", f"/_matrix/client/v3/join/{quote(room)}", token, body={}
        )

    def becomes(self, read: Callable[[], Any], want: Any, what: str) -> None:
        """Wait for what a background step writes after the reply."""
        for _ in range(100):
            if read() == want:
                return
            time.sleep(0.1)
        self.fail(f"{what} never became {want!r}")

    def managed(self, course: str, token: str) -> Dict[str, Any]:
        members = self.ok(
            "GET", P + "course_management/members", token, params={"room_id": course}
        )["members"]
        return {m["user_id"]: m for m in members}

    def suspend(self, token: str, course: str, user: str, on: bool = True) -> Any:
        return self.call(
            "POST",
            P + "course_management/suspend",
            token,
            body={"room_id": course, "user_id": user, "suspended": on},
        )

    def refused_suspended(self, resp: Any) -> None:
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual(resp.json()["errcode"], SUSPENDED, resp.text)

    async def test_suspension_end_to_end(self) -> None:
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        teacher, t_token = await self.teacher()
        _, o_token = await self.teacher("otherteacher")
        student, s_token = await self.new_user("student")
        server = teacher.split(":", 1)[1]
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
        self.becomes(
            lambda: self.managed(course, t_token).get(student, {}).get("status"),
            "managed",
            "the student's record",
        )
        sent = self.send(chat, t_token).json()["event_id"]
        side = self.ok(
            "POST",
            "/_matrix/client/v3/createRoom",
            t_token,
            body={"preset": "private_chat", "invite": [student]},
        )["room_id"]
        self.ok("POST", f"/_matrix/client/v3/join/{quote(side)}", s_token, body={})
        unprotected = self.course(o_token)

        # Nobody but the managing course's admin; not a course that is not
        # Protected.
        for token in (o_token, s_token):
            self.assertEqual(self.suspend(token, course, student).status_code, 403)
        self.assertEqual(self.suspend(o_token, unprotected, student).status_code, 409)
        self.assertEqual(self.send(chat, s_token).status_code, 200)

        self.assertEqual(self.suspend(t_token, course, student).status_code, 200)
        self.refused_suspended(self.send(chat, s_token))
        self.refused_suspended(self.join(unprotected, s_token))
        self.refused_suspended(
            self.call(
                "PUT",
                f"/_matrix/client/v3/profile/{quote(student)}/displayname",
                s_token,
                body={"displayname": "new"},
            )
        )
        # No inviting, and no starting a chat.
        self.refused_suspended(
            self.call(
                "POST",
                f"/_matrix/client/v3/rooms/{quote(chat)}/invite",
                s_token,
                body={"user_id": teacher},
            )
        )
        self.refused_suspended(
            self.call(
                "POST",
                "/_matrix/client/v3/createRoom",
                s_token,
                body={"preset": "private_chat"},
            )
        )
        # Still leaves a chat, reads, and reports a message.
        self.ok(
            "POST", f"/_matrix/client/v3/rooms/{quote(side)}/leave", s_token, body={}
        )
        self.ok(
            "GET",
            f"/_matrix/client/v3/rooms/{quote(chat)}/messages",
            s_token,
            params={"dir": "b"},
        )
        self.ok(
            "POST",
            f"/_matrix/client/v3/rooms/{quote(chat)}/report/{quote(sent)}",
            s_token,
            body={"reason": "rude"},
        )
        # The student, the roster and the history read it.
        self.assertEqual(
            self.ok("GET", P + "course_management/suspension", s_token),
            {"suspended": True, "room_id": course},
        )
        mine = self.ok("GET", P + "course_management/mine", s_token)
        self.assertEqual(mine["suspension"], {"suspended": True, "room_id": course})
        self.assertEqual(
            {u: m["suspended"] for u, m in self.managed(course, t_token).items()},
            {student: True},
        )

        self.assertEqual(
            self.suspend(t_token, course, student, on=False).status_code, 200
        )
        self.assertEqual(self.send(chat, s_token).status_code, 200)

        # Graduating from the only managing course ends a suspension.
        self.assertEqual(self.suspend(t_token, course, student).status_code, 200)
        self.ok(
            "POST",
            P + "course_management/graduate",
            t_token,
            body={"room_id": course, "user_ids": [student]},
        )
        self.becomes(
            lambda: self.ok("GET", P + "course_management/suspension", s_token)[
                "suspended"
            ],
            False,
            "the suspension ended by graduation",
        )
        self.assertEqual(self.join(unprotected, s_token).status_code, 200)
        events = self.ok(
            "GET",
            P + "student_invitations/managed_events",
            t_token,
            params={"room_id": course},
        )["events"]
        self.assertEqual(
            [
                (e["action"], e["detail"])
                for e in reversed(events)
                if e["action"] in ("suspended", "reinstated")
            ],
            [
                ("suspended", None),
                ("reinstated", None),
                ("suspended", None),
                ("reinstated", "graduated"),
            ],
        )
