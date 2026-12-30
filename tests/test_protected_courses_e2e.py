"""Protected courses (pangeachat/.github#799) against a real Synapse: the
course management route making a course private, ``knock`` and Protected;
the rules that keep it so and keep the event the module's own; a join by
class code and an approved request each recorded with how they joined; the
member already in it asked; leave and rejoin rows; and the room preview's
flag."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import psycopg2
import requests

from tests.base_e2e import BaseSynapseE2ETest
from tests.mock_cms_server import MockCmsServer
from tests.mock_moderation_server import MockModerationServer

P = "/_synapse/client/pangea/v1/"
CODE = "pr0tect"
LIMITS = {
    "rc_joins": {"local": {"per_second": 9999, "burst_count": 9999}},
    "rc_message": {"per_second": 9999, "burst_count": 9999},
    "rc_invites": {
        "per_room": {"per_second": 9999, "burst_count": 9999},
        "per_user": {"per_second": 9999, "burst_count": 9999},
    },
}


CONFIG: Dict[str, Any] = {
    "room_preview_state_event_types": [],
    "protected_courses_always_reachable": [],
}
CONTROL = "org.pangea.control"
CONTROL_BY = "org.pangea.control_by"


class ProtectedE2E(BaseSynapseE2ETest):
    """The requests both classes make; no tests of its own. The CMS is a
    mock, which answers whether a teacher is a verified educator."""

    cms: MockCmsServer
    cms_url: str

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.cms = MockCmsServer()
        cls.cms_url = cls.cms.start()
        cls.addClassCleanup(cls.cms.stop)

    def config(self) -> Dict[str, Any]:
        return {
            **CONFIG,
            "cms_base_url": self.cms_url,
            "cms_service_api_key": "test-api-key",
        }

    async def teacher(self, name: str = "teacher") -> Tuple[str, str]:
        """A verified educator: an address confirmed on the account, at which
        the CMS has a verified contact."""
        user_id, token = await self.new_user(name)
        address = f"{self.localpart(name)}@school.test"
        await self.confirm_address(user_id, address)
        self.cms.verify_educator(address)
        return user_id, token

    async def confirm_address(self, user_id: str, address: str) -> None:
        """Synapse confirms ``address`` on the account (the admin API)."""
        _, admin = await self.new_user(f"admin_for_{user_id[1:6]}", admin=True)
        self.ok(
            "PUT",
            f"/_synapse/admin/v2/users/{quote(user_id)}",
            admin,
            body={"threepids": [{"medium": "email", "address": address}]},
        )

    def call(
        self,
        method: str,
        path: str,
        token: str,
        body: Any = None,
        params: Optional[Dict[str, str]] = None,
    ) -> requests.Response:
        return requests.request(
            method,
            self.server_url + path,
            json=body,
            params=params,
            headers={"Authorization": "Bearer " + token},
            timeout=60,
        )

    def ok(self, method: str, path: str, token: str, **kw: Any) -> Any:
        resp = self.call(method, path, token, **kw)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def state(self, room: str, event_type: str, key: str = "") -> str:
        return (
            f"/_matrix/client/v3/rooms/{quote(room, safe='')}/state/{event_type}/{key}"
        )

    def course(self, token: str, plan: Optional[Dict[str, Any]] = None) -> str:
        """A course space anyone can join, with a course plan."""
        return self.ok(
            "POST",
            "/_matrix/client/v3/createRoom",
            token,
            body={
                "preset": "public_chat",
                "creation_content": {"type": "m.space"},
                "initial_state": [
                    {
                        "type": "pangea.course_plan",
                        "state_key": "",
                        "content": plan or {"uuid": "p"},
                    }
                ],
            },
        )["room_id"]

    def chat(self, space: str, token: str, server: str) -> str:
        """A public chat of ``space``, linked both ways."""
        room = self.ok(
            "POST",
            "/_matrix/client/v3/createRoom",
            token,
            body={
                "preset": "public_chat",
                "initial_state": [
                    {
                        "type": "m.space.parent",
                        "state_key": space,
                        "content": {"via": [server]},
                    }
                ],
            },
        )["room_id"]
        self.ok(
            "PUT",
            self.state(space, "m.space.child", room),
            token,
            body={"via": [server]},
        )
        return room

    def set_controls(self, room: str, token: str, **groups: Any) -> None:
        self.ok(
            "POST",
            P + "course_management/set",
            token,
            body={"room_id": room, **groups},
        )

    def invite_and_join(self, room: str, token: str, user: str, u_token: str) -> None:
        self.ok(
            "POST",
            f"/_matrix/client/v3/rooms/{quote(room)}/invite",
            token,
            body={"user_id": user},
        )
        self.ok("POST", f"/_matrix/client/v3/join/{quote(room)}", u_token, body={})

    def join(self, room: str, token: str) -> requests.Response:
        return self.call(
            "POST", f"/_matrix/client/v3/join/{quote(room)}", token, body={}
        )

    def becomes(self, read: Callable[[], Any], want: Any, what: str) -> None:
        """Wait for a record the join hook writes after the join returns:
        Synapse runs ``on_new_event`` in the background. The same 10 s as
        ``membership_becomes``, read every half second to stay inside the
        module routes' rate limits."""
        got = None
        for _ in range(20):
            got = read()
            if got == want:
                return
            time.sleep(0.5)
        self.fail(f"{what}: last seen {got!r}, wanted {want!r}")

    def membership_becomes(self, room: str, user: str, token: str, want: str) -> None:
        for _ in range(100):
            got = self.call("GET", self.state(room, "m.room.member", user), token)
            if got.status_code == 200 and got.json().get("membership") == want:
                return
            time.sleep(0.1)
        self.fail(f"{user} never became {want} in {room}")

    def analytics_room(self, user: str, token: str) -> str:
        """The student's analytics room for Spanish, knock-joinable as in
        production, named in their profile as the app records it."""
        room = self.ok(
            "POST",
            "/_matrix/client/v3/createRoom",
            token,
            body={
                "preset": "private_chat",
                "creation_content": {"type": "p.analytics", "lang_code": "es"},
                "initial_state": [
                    {
                        "type": "m.room.join_rules",
                        "state_key": "",
                        "content": {"join_rule": "knock"},
                    }
                ],
            },
        )["room_id"]
        self.ok(
            "PUT",
            f"/_matrix/client/v3/profile/{quote(user)}/pangea.analytics_profile",
            token,
            body={
                "pangea.analytics_profile": {
                    "analytics": {"es": {"analytics_room_id": room}}
                }
            },
        )
        return room

    def make_admin(self, course: str, token: str, user: str) -> None:
        levels = self.ok("GET", self.state(course, "m.room.power_levels"), token)
        levels["users"][user] = 100
        self.ok("PUT", self.state(course, "m.room.power_levels"), token, body=levels)

    def stays(self, room: str, user: str, token: str, want: str) -> None:
        for _ in range(20):
            got = self.ok("GET", self.state(room, "m.room.member", user), token)
            self.assertEqual(got["membership"], want)
            time.sleep(0.1)


class TestProtectedCoursesE2E(ProtectedE2E):
    def share_analytics(
        self, course: str, analytics: str, token: str, teacher: str
    ) -> None:
        joined = self.ok(
            "POST",
            "/_synapse/client/pangea/v1/grant_instructor_analytics_access",
            token,
            body={"mx_course_id": course, "mx_analytics_room_id": analytics},
        )
        self.assertEqual(
            (joined["instructors_joined"], joined["errors"]),
            ([{"user_id": teacher, "action": "joined"}], []),
        )
        # The join follows the answer.
        self.membership_becomes(analytics, teacher, token, "join")

    def ledger(self, room: str, token: str) -> list:
        events = self.ok(
            "GET",
            P + "student_invitations/managed_events",
            token,
            params={"room_id": room},
        )["events"]
        return [(e["user_id"], e["action"], e["via"]) for e in reversed(events)]

    def left_unseen(self, room: str, token: str, since: int) -> Dict[str, Any]:
        return self.ok(
            "GET",
            P + "course_management/left_unseen",
            token,
            params={"room_id": room, "since_ms": str(since)},
        )

    def records(self, room: str, token: str) -> Dict[str, Any]:
        members = self.ok(
            "GET", P + "course_management/members", token, params={"room_id": room}
        )["members"]
        return {m["user_id"]: (m["status"], m["joined_via"]) for m in members}

    async def test_a_protected_course_end_to_end(self) -> None:
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        teacher, t_token = await self.teacher()
        early, e_token = await self.new_user("early")
        coder, c_token = await self.new_user("coder")
        asker, a_token = await self.new_user("asker")
        room = self.ok(
            "POST",
            "/_matrix/client/v3/createRoom",
            t_token,
            body={
                "preset": "public_chat",
                "visibility": "public",
                "creation_content": {"type": "m.space"},
            },
        )["room_id"]
        self.ok(
            "PUT",
            self.state(room, "m.room.join_rules"),
            t_token,
            body={"join_rule": "public", "access_code": CODE},
        )
        self.ok("POST", f"/_matrix/client/v3/join/{quote(room)}", e_token, body={})

        # Only the module writes the event, even for the course admin.
        resp = self.call(
            "PUT",
            self.state(room, "pangea.course_management"),
            t_token,
            body={"protected": True},
        )
        self.assertEqual(resp.status_code, 403, resp.text)
        # A student is no course admin.
        resp = self.call(
            "POST",
            P + "course_management/set",
            e_token,
            body={"room_id": room, "protected": True},
        )
        self.assertEqual(resp.status_code, 403, resp.text)

        body = self.ok(
            "POST",
            P + "course_management/set",
            t_token,
            body={"room_id": room, "protected": True},
        )
        self.assertEqual(body["asked"], [early])
        self.assertEqual(
            self.ok("GET", self.state(room, "m.room.join_rules"), t_token),
            {"join_rule": "knock", "access_code": CODE},
        )
        directory = f"/_matrix/client/v3/directory/list/room/{quote(room)}"
        self.assertEqual(self.ok("GET", directory, t_token)["visibility"], "private")
        flag = self.ok("GET", self.state(room, "pangea.course_management"), t_token)
        self.assertTrue(flag["protected"])
        self.assertFalse(flag["outside"]["dms"])

        # It stays private, knock, and Protected.
        for method, path, payload in (
            ("PUT", directory, {"visibility": "public"}),
            ("PUT", self.state(room, "m.room.join_rules"), {"join_rule": "public"}),
        ):
            resp = self.call(method, path, t_token, body=payload)
            self.assertEqual(resp.status_code, 403, (path, resp.text))
        flag_id = self.ok(
            "GET",
            f"/_matrix/client/v3/rooms/{quote(room)}/state",
            t_token,
        )
        (flag_event,) = [e for e in flag_id if e["type"] == "pangea.course_management"]
        resp = self.call(
            "PUT",
            f"/_matrix/client/v3/rooms/{quote(room)}/redact/"
            f"{quote(flag_event['event_id'])}/t1",
            t_token,
            body={},
        )
        self.assertEqual(resp.status_code, 403, resp.text)

        # The class code: the module's invitation names it, the join manages.
        self.ok("POST", P + "knock_with_code", c_token, body={"access_code": CODE})
        self.ok("POST", f"/_matrix/client/v3/join/{quote(room)}", c_token, body={})
        # An approved request.
        self.ok("POST", f"/_matrix/client/v3/knock/{quote(room)}", a_token, body={})
        self.ok(
            "POST",
            f"/_matrix/client/v3/rooms/{quote(room)}/invite",
            t_token,
            body={"user_id": asker},
        )
        self.ok("POST", f"/_matrix/client/v3/join/{quote(room)}", a_token, body={})
        # No member names their own way in.
        resp = self.call(
            "PUT",
            self.state(room, "m.room.member", asker),
            a_token,
            body={"membership": "join", "org.pangea.joined_via": "claim"},
        )
        self.assertEqual(resp.status_code, 403, resp.text)

        # The code student cannot leave on their own, but is removed by the
        # teacher and comes back.
        resp = self.call(
            "POST", f"/_matrix/client/v3/rooms/{quote(room)}/leave", c_token, body={}
        )
        self.assertEqual(resp.status_code, 403, resp.text)
        self.ok(
            "POST",
            f"/_matrix/client/v3/rooms/{quote(room)}/kick",
            t_token,
            body={"user_id": coder},
        )
        self.ok("POST", P + "knock_with_code", c_token, body={"access_code": CODE})
        self.ok("POST", f"/_matrix/client/v3/join/{quote(room)}", c_token, body={})

        self.becomes(
            lambda: self.records(room, t_token),
            {
                early: ("managed", "unknown"),
                coder: ("managed", "code"),
                asker: ("managed", "request"),
            },
            "the records",
        )
        self.becomes(
            lambda: self.ledger(room, t_token),
            [
                (None, "control_changed", None),  # made Protected
                (None, "control_changed", None),  # so outside media off
                (early, "management_started", "unknown"),
                (coder, "management_started", "code"),
                (asker, "management_started", "request"),
                (coder, "removed", "code"),
                (coder, "rejoined", "code"),
            ],
            "the ledger",
        )
        self.assertNotIn(teacher, self.records(room, t_token))

        # A control change: one course-level row, however many are managed.        self.assertNotIn(teacher, self.records(room, t_token))

        # A control change: one course-level row, however many are managed.
        before = [r for r in self.ledger(room, t_token) if r[1] == "control_changed"]
        self.ok(
            "POST",
            P + "course_management/set",
            t_token,
            body={"room_id": room, "outside": {"calls": True}},
        )
        changed = [r for r in self.ledger(room, t_token) if r[1] == "control_changed"]
        self.assertEqual(changed[len(before) :], [(None, "control_changed", None)])

        # The preview carries the flag, never the controls.
        preview = self.ok(
            "GET",
            "/_synapse/client/unstable/org.pangea/room_preview",
            c_token,
            params={"rooms": room},
        )["rooms"][room]
        self.assertEqual(
            preview["pangea.course_management"]["default"]["content"],
            {"protected": True},
        )

        # Deleting the course takes its managed students out, though none may
        # leave it on their own.
        self.assertEqual(
            self.ok(
                "POST",
                "/_synapse/client/pangea/v1/delete_room",
                t_token,
                body={"room_id": room},
            )["message"],
            "Deleted",
        )
        self.becomes(
            lambda: room
            in self.ok("GET", "/_matrix/client/v3/joined_rooms", c_token)[
                "joined_rooms"
            ],
            False,
            "the managed student out of the deleted course",
        )

    def refused(self, resp: requests.Response, control: str, by: str = "you") -> None:
        """Refused by ``control``, which belongs to the requester's own
        managing course (``by`` "you") or the other party's ("them")."""
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual(resp.json().get(CONTROL), control, resp.text)
        self.assertEqual(resp.json().get(CONTROL_BY), by, resp.text)

    def dm(self, token: str, other: str) -> requests.Response:
        return self.call(
            "POST",
            "/_matrix/client/v3/createRoom",
            token,
            body={"preset": "private_chat", "is_direct": True, "invite": [other]},
        )

    def send(
        self,
        room: str,
        token: str,
        kind: str = "m.room.message",
        body: Optional[Dict[str, Any]] = None,
    ) -> requests.Response:
        return self.call(
            "PUT",
            f"/_matrix/client/v3/rooms/{quote(room)}/send/{kind}/t{time.monotonic_ns()}",
            token,
            body=body if body is not None else {"msgtype": "m.text", "body": "hi"},
        )

    async def test_an_invited_existing_account_is_added_without_being_asked(
        self,
    ) -> None:
        """Accounts older than their invitations (#513): one claimed as it
        signs in, one opening its link with the answer an older app sends, one
        in a course that is not Protected, and the course's own admin."""
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        teacher, t_token = await self.teacher()
        names = ("signer", "opener", "private")
        users = {name: await self.new_user(name) for name in names}
        emails = {name: f"{self.localpart(name)}@pupil.test" for name in names}
        # So each account is older than its invitation by Synapse's clock,
        # which keeps an account's age in seconds.
        time.sleep(1.1)
        course, private = self.course(t_token), self.course(t_token)
        self.set_controls(course, t_token, protected=True)
        for name, (user_id, _) in users.items():
            await self.confirm_address(user_id, emails[name])
        emails["teacher"] = f"{self.localpart('teacher')}@school.test"

        def add(room: str, *who: str) -> List[str]:
            added = self.ok(
                "POST",
                P + "student_invitations/add",
                t_token,
                body={
                    "room_id": room,
                    "emails": [emails[name] for name in who],
                    "source": "manual",
                },
            )["invitations"]
            return [i["invitation_id"] for i in added]

        (to_open,) = add(course, "opener")
        opened = self.ok(
            "POST",
            P + f"student_invitations/{to_open}/open",
            users["opener"][1],
            body={"consent": True},
        )
        self.assertEqual(opened["result"], "claimed")
        _, own = add(course, "signer", "teacher")
        add(private, "private")
        for name in ("signer", "private", "teacher"):
            await self.login_user(self.localpart(name), "pw")
        self.membership_becomes(course, users["signer"][0], t_token, "join")
        self.membership_becomes(private, users["private"][0], t_token, "join")
        self.assertEqual(
            self.records(course, t_token),
            {
                users["signer"][0]: ("managed", "email"),
                users["opener"][0]: ("managed", "email"),
            },
        )
        # What manages each account now: a record in a course that is not
        # Protected manages no one.
        for name, courses in (("signer", [course]), ("private", [])):
            mine = self.ok("GET", P + "course_management/mine", users[name][1])
            self.assertEqual([c["room_id"] for c in mine["courses"]], courses)
        # The admin's own invitation was claimed, and manages no one.
        invited = self.ok(
            "GET",
            P + "student_invitations/list",
            t_token,
            params={"room_id": course},
        )["invitations"]
        (claimed,) = [r for r in invited if r["invitation_id"] == own]
        self.assertEqual(claimed["state"], "joined")

    async def test_the_controls_end_to_end(self) -> None:
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        teacher, t_token = await self.teacher()
        student, s_token = await self.new_user("student")
        mate, m_token = await self.new_user("mate")
        outsider, o_token = await self.new_user("outsider")
        server = teacher.split(":", 1)[1]

        # The student is already in another course and its chat.
        other = self.course(o_token)
        other_chat = self.chat(other, o_token, server)
        for room in (other, other_chat):
            self.ok("POST", f"/_matrix/client/v3/join/{quote(room)}", s_token, body={})
        said = self.send(other_chat, s_token)
        self.assertEqual(said.status_code, 200, said.text)

        # Protected course A; the student and a classmate join by invitation.
        course = self.course(t_token)
        self.set_controls(course, t_token, protected=True)
        for user, token in ((student, s_token), (mate, m_token)):
            self.ok(
                "POST",
                f"/_matrix/client/v3/rooms/{quote(course)}/invite",
                t_token,
                body={"user_id": user},
            )
            self.ok("POST", f"/_matrix/client/v3/join/{quote(course)}", token, body={})

        # Managed: still a member of the other course, so its teacher keeps
        # them on the roster, but they take no part in it: no message, no
        # redaction, no call, no joining or being invited into its rooms. They
        # cannot browse or create courses either.
        self.stays_joined([other, other_chat], student, o_token)
        self.refused(self.send(other_chat, s_token), "outside.other_courses")
        redact = self.call(
            "PUT",
            f"/_matrix/client/v3/rooms/{quote(other_chat)}/redact/"
            f"{quote(said.json()['event_id'])}/r{time.monotonic_ns()}",
            s_token,
            body={},
        )
        self.refused(redact, "outside.other_courses")
        self.refused(
            self.send(other_chat, s_token, "org.matrix.msc4075.rtc.notification"),
            "outside.other_courses",
        )
        session = self.chat(other, o_token, server)
        self.refused(self.join(session, s_token), "outside.other_courses")
        self.refused(
            self.call(
                "POST",
                f"/_matrix/client/v3/rooms/{quote(session)}/invite",
                o_token,
                {"user_id": student},
            ),
            "outside.other_courses",
            by="them",
        )
        self.ok(
            "GET",
            f"/_matrix/client/v3/rooms/{quote(other_chat)}/messages",
            s_token,
            params={"dir": "b"},
        )
        self.refused(
            self.call("GET", "/_synapse/client/pangea/v1/public_courses", s_token),
            "outside.other_courses",
        )
        resp = self.call(
            "POST",
            "/_matrix/client/v3/createRoom",
            s_token,
            body={"creation_content": {"type": "m.space"}},
        )
        self.refused(resp, "outside.other_courses")
        mine = self.ok("GET", P + "course_management/mine", s_token)
        self.assertEqual([c["room_id"] for c in mine["courses"]], [course])
        self.assertFalse(mine["controls"]["outside"]["dms"])
        self.assertTrue(mine["controls"]["in_course"]["dms"])

        # A DM with someone outside: refused both ways.
        self.refused(self.dm(o_token, student), "outside.dms", by="them")
        self.refused(self.dm(s_token, outsider), "outside.dms")
        # No invitation reaches past the control, either way, in any room no
        # course owns: the student's own group, a room of their own, or a room
        # an outsider made.
        joined = self.ok("GET", "/_matrix/client/v3/joined_rooms", s_token)
        group = self.call(
            "POST",
            "/_matrix/client/v3/createRoom",
            s_token,
            body={"invite": [mate, outsider]},
        )
        self.refused(group, "outside.dms")
        # Refused whole, before the room exists, not left half made.
        self.assertEqual(
            self.ok("GET", "/_matrix/client/v3/joined_rooms", s_token), joined
        )
        own = self.ok("POST", "/_matrix/client/v3/createRoom", s_token, body={})
        invite = f"/_matrix/client/v3/rooms/{quote(own['room_id'])}/invite"
        self.ok("POST", invite, s_token, body={"user_id": mate})
        self.refused(
            self.call("POST", invite, s_token, {"user_id": outsider}), "outside.dms"
        )
        theirs = self.ok("POST", "/_matrix/client/v3/createRoom", o_token, body={})
        self.refused(
            self.call(
                "POST",
                f"/_matrix/client/v3/rooms/{quote(theirs['room_id'])}/invite",
                o_token,
                {"user_id": student},
            ),
            "outside.dms",
            by="them",
        )
        # A classmate's group is allowed.
        classmates = self.call(
            "POST",
            "/_matrix/client/v3/createRoom",
            s_token,
            body={"invite": [mate, teacher]},
        )
        self.assertEqual(classmates.status_code, 200, classmates.text)
        # The course admin is always reachable.
        admin_dm = self.dm(t_token, student)
        self.assertEqual(admin_dm.status_code, 200, admin_dm.text)
        admin_dm_id = admin_dm.json()["room_id"]
        self.ok(
            "POST", f"/_matrix/client/v3/join/{quote(admin_dm_id)}", s_token, body={}
        )
        self.assertEqual(self.send(admin_dm_id, s_token).status_code, 200)

        # A classmate DM is allowed until the in-course control is turned off.
        mate_dm = self.dm(m_token, student)
        self.assertEqual(mate_dm.status_code, 200, mate_dm.text)
        mate_dm_id = mate_dm.json()["room_id"]
        self.ok(
            "POST", f"/_matrix/client/v3/join/{quote(mate_dm_id)}", s_token, body={}
        )
        self.assertEqual(self.send(mate_dm_id, m_token).status_code, 200)
        # Made Protected now: images and videos start off outside the course
        # and on in it. A classmate's DM is in the course; the in-course switch
        # refuses each managed student, never with the course admin.
        image = {"msgtype": "m.image", "body": "a.png", "url": "mxc://x/y"}
        self.assertFalse(mine["controls"]["outside"]["media"])
        self.assertTrue(mine["controls"]["in_course"]["media"])
        self.assertEqual(self.send(mate_dm_id, s_token, body=image).status_code, 200)
        self.set_controls(course, t_token, in_course={"media": False})
        self.refused(self.send(mate_dm_id, s_token, body=image), "in_course.media")
        self.refused(self.send(mate_dm_id, m_token, body=image), "in_course.media")
        self.assertEqual(self.send(admin_dm_id, s_token, body=image).status_code, 200)
        self.assertEqual(self.send(admin_dm_id, t_token, body=image).status_code, 200)
        self.set_controls(course, t_token, in_course={"media": True})
        self.assertEqual(self.send(mate_dm_id, s_token, body=image).status_code, 200)
        # A MatrixRTC ring is a call, refused both ways while calls are off;
        # a message beside it is not.
        ring = "org.matrix.msc4075.rtc.notification"
        self.set_controls(course, t_token, in_course={"calls": False})
        self.refused(self.send(mate_dm_id, s_token, ring), "in_course.calls")
        self.refused(self.send(mate_dm_id, m_token, ring), "in_course.calls")
        self.assertEqual(self.send(mate_dm_id, s_token).status_code, 200)
        self.set_controls(course, t_token, in_course={"calls": True})
        self.assertEqual(self.send(mate_dm_id, s_token, ring).status_code, 200)
        self.set_controls(course, t_token, in_course={"dms": False})
        self.refused(self.send(mate_dm_id, m_token), "in_course.dms")
        self.refused(self.send(mate_dm_id, s_token), "in_course.dms")

        # A call is refused where calls are off.
        alone = self.ok("POST", "/_matrix/client/v3/createRoom", s_token, body={})
        self.refused(
            self.send(alone["room_id"], s_token, "m.call.invite"), "outside.calls"
        )
        self.assertEqual(self.send(alone["room_id"], s_token).status_code, 200)
        # So are images and videos: outside the course, off since it was made
        # Protected.
        self.refused(self.send(alone["room_id"], s_token, body=image), "outside.media")

        # Turned on: they take part in the other course again, and joining is
        # allowed; nothing was ever taken from them.
        self.set_controls(course, t_token, outside={"other_courses": True})
        self.assertEqual(self.send(other_chat, s_token).status_code, 200)
        self.assertEqual(self.join(session, s_token).status_code, 200)
        self.ok("GET", "/_synapse/client/pangea/v1/public_courses", s_token)
        third = self.course(o_token)
        self.assertEqual(self.join(third, s_token).status_code, 200)
        # Allowed to make a course, but not to invite someone outside into it.
        joined = self.ok("GET", "/_matrix/client/v3/joined_rooms", s_token)
        space = self.call(
            "POST",
            "/_matrix/client/v3/createRoom",
            s_token,
            body={"creation_content": {"type": "m.space"}, "invite": [outsider]},
        )
        self.refused(space, "outside.dms")
        self.assertEqual(
            self.ok("GET", "/_matrix/client/v3/joined_rooms", s_token), joined
        )

        # Someone unmanaged is unaffected.
        bystander, _ = await self.new_user("bystander")
        plain = self.dm(o_token, bystander)
        self.assertEqual(plain.status_code, 200, plain.text)

    async def test_a_sign_in_claim_refused_by_a_control_is_reported_only_when_it_is_not_the_students(
        self,
    ) -> None:
        """An invitation claimed at sign-in into a course that is not public,
        so Synapse asks the controls about the invite: a student whose own
        Protected course has other courses off is refused and nothing is
        reported (SYNAPSE-FF); one refused because of the inviting teacher's
        course is reported, naming the control."""
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        _, t_token = await self.teacher()
        managed, m_token = await self.new_user("managed")
        free, _ = await self.new_user("free")
        # Teaches a course of their own and is a student in the Protected one.
        both, b_token = await self.new_user("both")
        _, o_token = await self.new_user("other_teacher")
        # Made before ``both`` is managed: afterwards they cannot make one.
        courses = {admin: self.course(admin) for admin in (o_token, b_token)}
        for admin, course in courses.items():
            self.ok(
                "PUT",
                self.state(course, "m.room.join_rules"),
                admin,
                body={"join_rule": "knock"},
            )
        protected = self.course(t_token)
        self.set_controls(protected, t_token, protected=True)
        for user_id, token in ((managed, m_token), (both, b_token)):
            self.invite_and_join(protected, t_token, user_id, token)
        self.becomes(
            lambda: set(self.records(protected, t_token)),
            {managed, both},
            "both managed",
        )

        async def sign_in(name: str, user_id: str, admin: str) -> str:
            """Invite the account to ``admin``'s knock-only course, sign it
            in, and return the log lines about that invitation."""
            course = courses[admin]
            email = f"{self.localpart(name)}@pupil.test"
            await self.confirm_address(user_id, email)
            (added,) = self.ok(
                "POST",
                P + "student_invitations/add",
                admin,
                body={"room_id": course, "emails": [email], "source": "manual"},
            )["invitations"]
            await self.login_user(self.localpart(name), "pw")
            short = added["invitation_id"][:8]
            found: List[str] = []

            def seen() -> bool:
                found[:] = [
                    line
                    for line in self.server_log()
                    if short in line and "at sign-in" in line
                ]
                return bool(found)

            self.becomes(seen, True, "the claim logged")
            (row,) = self.ok(
                "GET",
                P + "student_invitations/list",
                admin,
                params={"room_id": course},
            )["invitations"]
            self.assertEqual(row["state"], "invited")
            return "\n".join(found)

        own = await sign_in("managed", managed, o_token)
        self.assertIn("refused by the control outside.other_courses", own)
        self.assertNotIn("failed", own)
        teachers = await sign_in("free", free, b_token)
        self.assertIn("failed (ClaimJoinFailed)", teachers)
        self.assertIn("control=outside.other_courses", teachers)
        self.assertIn("control_by=them", teachers)

    async def test_a_managed_course_admin_is_kept_out_of_a_new_session_unreported(
        self,
    ) -> None:
        """A managed student who is admin of a course of their own is refused
        when the module joins that course's admins to a new session, on
        purpose: making a course is no way out of management. The refusal
        names the control and is not reported (SYNAPSE-F2), and the course's
        other admin is still joined."""
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        _, t_token = await self.teacher()
        student, s_token = await self.new_user("student")
        # Sorts after the student, so is joined after the refusal.
        other_admin, a_token = await self.new_user("the_other_admin")
        learner, l_token = await self.new_user("learner")
        # Made before they are managed: afterwards they cannot make one.
        own = self.ok(
            "POST",
            "/_matrix/client/v3/createRoom",
            s_token,
            body={
                "preset": "public_chat",
                "creation_content": {"type": "m.space"},
                "power_level_content_override": {"events": {"m.space.child": 0}},
                "initial_state": [
                    {
                        "type": "pangea.course_plan",
                        "state_key": "",
                        "content": {"uuid": "p"},
                    }
                ],
            },
        )["room_id"]
        for token in (a_token, l_token):
            self.assertEqual(self.join(own, token).status_code, 200)
        levels = self.state(own, "m.room.power_levels")
        power = self.ok("GET", levels, s_token)
        power["users"] = {**power.get("users", {}), other_admin: 100}
        self.ok("PUT", levels, s_token, body=power)

        protected = self.course(t_token)
        self.set_controls(protected, t_token, protected=True)
        self.invite_and_join(protected, t_token, student, s_token)
        self.becomes(
            lambda: set(self.records(protected, t_token)), {student}, "managed"
        )

        server = learner.split(":", 1)[1]

        def share(parent_first: bool) -> Tuple[str, str]:
            """A session of the learner's linked into the course, and what
            the module logged of the student. The app links the session under
            the course first and names its parent just after, while the joins
            run, so they can see it either way."""
            initial: List[Dict[str, Any]] = [
                {
                    "type": "m.room.join_rules",
                    "state_key": "",
                    "content": {
                        "join_rule": "knock_restricted",
                        "allow": [{"type": "m.room_membership", "room_id": own}],
                    },
                }
            ]
            if parent_first:
                initial.append(
                    {
                        "type": "m.space.parent",
                        "state_key": own,
                        "content": {"via": [server]},
                    }
                )
            session = self.ok(
                "POST",
                "/_matrix/client/v3/createRoom",
                l_token,
                body={
                    "preset": "private_chat",
                    "creation_content": {"type": "p.activity.session:act-1"},
                    "initial_state": initial,
                },
            )["room_id"]
            self.ok(
                "PUT",
                self.state(own, "m.space.child", session),
                l_token,
                body={"via": [server]},
            )

            def lines() -> List[str]:
                return [
                    line
                    for line in self.server_log()
                    if "- course_session_admins " in line and session in line
                ]

            self.becomes(
                lambda: any("linked into" in line for line in lines()), True, "handled"
            )
            return session, "\n".join(line for line in lines() if student in line)

        # Other courses are off, then on. With them on, a join that runs before
        # the session names its course is judged as a direct message and
        # refused though the controls allow the course: a fault, so reported.
        for parent_first, said, unsaid in (
            (True, "refused by the control outside.other_courses", "failed"),
            (False, "join failed", "refused by the control"),
        ):
            with self.subTest(parent_first=parent_first):
                if not parent_first:
                    self.set_controls(
                        protected, t_token, outside={"other_courses": True}
                    )
                session, about = share(parent_first)
                self.assertIn(said, about)
                self.assertNotIn(unsaid, about)
                joined = self.ok(
                    "GET",
                    f"/_matrix/client/v3/rooms/{quote(session, safe='')}/joined_members",
                    l_token,
                )["joined"]
                self.assertEqual(set(joined), {learner, other_admin})

    async def test_a_refused_way_in_names_the_control(self) -> None:
        """Every module route that joins or invites a managed student answers
        the controls' refusal as a 403 naming the control, not a 500 or an
        unknown code (pangeachat/.github#799)."""
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        teacher, t_token = await self.teacher()
        student, s_token = await self.new_user("student")
        _, o_token = await self.new_user("other_teacher")
        outsider, _ = await self.new_user("outsider")
        early, e_token = await self.new_user("early")
        _, ops_token = await self.new_user("ops", admin=True)

        course = self.course(t_token)
        self.set_controls(course, t_token, protected=True)
        self.invite_and_join(course, t_token, student, s_token)
        self.becomes(
            lambda: [
                c["room_id"]
                for c in self.ok("GET", P + "course_management/mine", s_token)[
                    "courses"
                ]
            ],
            [course],
            "the student managed",
        )

        # A class code of another course: joining other courses is off.
        other = self.course(o_token)
        code = f"k{uuid.uuid4().hex[:5]}7"
        self.ok(
            "PUT",
            self.state(other, "m.room.join_rules"),
            o_token,
            body={"join_rule": "knock", "access_code": code},
        )
        resp = self.call("POST", P + "knock_with_code", s_token, {"access_code": code})
        self.refused(resp, "outside.other_courses")
        self.assertEqual(resp.json()["errcode"], "M_FORBIDDEN", resp.text)

        # The team's room assignment names the control per student.
        results = self.ok(
            "POST",
            P + "assign_room_membership",
            ops_token,
            body={"room_id": other, "user_ids": [student], "force_join": True},
        )["results"]
        self.assertFalse(results[0]["success"], results)
        self.assertEqual(results[0].get(CONTROL), "outside.other_courses", results)
        self.assertEqual(results[0].get(CONTROL_BY), "them", results)

        # A direct message with someone outside the course.
        resp = self.call(
            "POST",
            P + "ensure_direct_message",
            ops_token,
            {"user_ids": [student, outsider]},
        )
        # The team's caller is never managed: the control is the student's.
        self.refused(resp, "outside.dms", by="them")

        # A member already in a course made Protected is managed at once, and
        # ``mine`` lists the course until the student has read the notice.
        second = self.course(t_token)
        self.ok("POST", f"/_matrix/client/v3/join/{quote(second)}", e_token, body={})
        self.set_controls(second, t_token, protected=True)

        def mine(token: str) -> Tuple[List[str], List[Dict[str, str]]]:
            got = self.ok("GET", P + "course_management/mine", token)
            return [c["room_id"] for c in got["courses"]], got["made_protected"]

        told = [{"room_id": second, "protected_by": teacher}]
        self.assertEqual(mine(e_token), ([second], told))
        # One who joined a Protected course is told nothing.
        self.assertEqual(mine(s_token), ([course], []))
        for _ in range(2):
            self.ok(
                "POST",
                P + "course_management/protected_seen",
                e_token,
                body={"room_id": second},
            )
        self.assertEqual(mine(e_token), ([second], []))
        resp = self.call(
            "POST", P + "course_management/protected_seen", s_token, {"room_id": course}
        )
        self.assertEqual(resp.status_code, 404, resp.text)

    async def test_only_a_verified_educator_makes_a_course_protected(self) -> None:
        """The CMS's verified-educator record, asked by the addresses Synapse
        confirmed, is the gate; a CMS that cannot answer is a 503, not a no."""
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        unverified, u_token = await self.new_user("unverified")
        course = self.course(u_token)
        protect = {"room_id": course, "protected": True}

        # No confirmed address, then one with no verified contact: refused.
        for step in ("no address", "unverified address"):
            if step == "unverified address":
                await self.confirm_address(
                    unverified, f"{self.localpart('unverified')}@school.test"
                )
            resp = self.call("POST", P + "course_management/set", u_token, protect)
            self.assertEqual(resp.status_code, 403, (step, resp.text))
            self.assertEqual(
                resp.json()["errcode"], "ORG.PANGEA.NOT_VERIFIED_EDUCATOR", step
            )

        # The CMS failing: a distinct answer, and nothing changed.
        self.cms.verify_educator(f"{self.localpart('unverified')}@school.test")
        self.cms.set_verified_status(500)
        try:
            resp = self.call("POST", P + "course_management/set", u_token, protect)
        finally:
            self.cms.set_verified_status(200)
        self.assertEqual(resp.status_code, 503, resp.text)
        self.assertEqual(resp.json()["errcode"], "ORG.PANGEA.VERIFICATION_UNAVAILABLE")
        flag = self.call("GET", self.state(course, "pangea.course_management"), u_token)
        self.assertEqual(flag.status_code, 404, flag.text)

        # The app asks the same check before offering Protected.
        self.cms.set_verified_status(500)
        try:
            resp = self.call("GET", P + "course_management/verified", u_token)
        finally:
            self.cms.set_verified_status(200)
        self.assertEqual(resp.status_code, 503, resp.text)
        self.assertEqual(resp.json()["errcode"], "ORG.PANGEA.VERIFICATION_UNAVAILABLE")
        self.assertEqual(
            self.ok("GET", P + "course_management/verified", u_token),
            {"verified": True},
        )
        _, n_token = await self.new_user("nobody")
        self.assertEqual(
            self.ok("GET", P + "course_management/verified", n_token),
            {"verified": False},
        )

        # Verified now: the course becomes Protected.
        self.ok("POST", P + "course_management/set", u_token, body=protect)

    def stays_joined(self, rooms: List[str], user: str, token: str) -> None:
        """Still joined after the background reconcile has had time to run."""
        for _ in range(8):
            for room in rooms:
                got = self.ok("GET", self.state(room, "m.room.member", user), token)
                self.assertEqual(got.get("membership"), "join", (room, got))
            time.sleep(0.5)

    async def test_deleting_the_course_releases_those_it_manages(self) -> None:
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        _, t_token = await self.teacher()
        course = self.course(t_token)
        _, s_token = await self.new_user("student")
        self.ok("POST", f"/_matrix/client/v3/join/{quote(course)}", s_token, body={})
        self.set_controls(course, t_token, protected=True)

        def mine() -> Tuple[int, int]:
            got = self.ok("GET", P + "course_management/mine", s_token)
            return len(got["courses"]), len(got["made_protected"])

        self.assertEqual(mine(), (1, 1))
        self.pangea_delete_room(course, t_token)
        self.assertEqual(mine(), (0, 0))

    async def test_a_student_managed_by_two_courses_stays_in_both(self) -> None:
        """A course that manages the student is never another course to its
        sibling: neither takes them out of the other (more restrictive wins
        applies to the controls only)."""
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        teacher, t_token = await self.teacher()
        second, s2_token = await self.teacher("second")
        student, s_token = await self.new_user("student")
        server = teacher.split(":", 1)[1]
        rooms = []
        for token in (t_token, s2_token):
            space = self.course(token)
            chat = self.chat(space, token, server)
            for room in (space, chat):
                self.ok(
                    "POST", f"/_matrix/client/v3/join/{quote(room)}", s_token, body={}
                )
            rooms.append((space, chat, token))
        for space, _, token in rooms:
            body = self.ok(
                "POST",
                P + "course_management/set",
                token,
                body={"room_id": space, "protected": True},
            )
            self.assertEqual(body["asked"], [student])
            for room_space, room_chat, room_token in rooms:
                self.stays_joined([room_space, room_chat], student, room_token)
        # Managed by both: each course's rooms are their own.
        for _, chat, _ in rooms:
            self.assertEqual(self.send(chat, s_token).status_code, 200)
        mine = self.ok("GET", P + "course_management/mine", s_token)
        self.assertEqual(
            sorted(c["room_id"] for c in mine["courses"]),
            sorted(space for space, _, _ in rooms),
        )

    def default_chat(
        self, space: str, token: str, server: str, prefix: str, posts_at: int
    ) -> str:
        """A default chat as the client makes it: the alias prefix the
        default-chat sync reads, the course's members admitted by join rule,
        posting at ``posts_at`` (50 in Announcements, so only the admins
        post), and linked both ways."""
        localpart = space.split(":", 1)[0][1:]
        room = self.ok(
            "POST",
            "/_matrix/client/v3/createRoom",
            token,
            body={
                "preset": "public_chat",
                "room_alias_name": f"{prefix}_{localpart}_{self.tag}",
                "power_level_content_override": {
                    "invite": 50,
                    "events_default": posts_at,
                    "users_default": 0,
                },
                "initial_state": [
                    {
                        "type": "m.room.join_rules",
                        "state_key": "",
                        "content": {
                            "join_rule": "knock_restricted",
                            "allow": [{"type": "m.room_membership", "room_id": space}],
                        },
                    },
                    {
                        "type": "m.space.parent",
                        "state_key": space,
                        "content": {"via": [server]},
                    },
                ],
            },
        )["room_id"]
        self.ok(
            "PUT",
            self.state(space, "m.space.child", room),
            token,
            body={"via": [server]},
        )
        return room

    async def test_course_chats_off_keeps_students_out_but_announcements(
        self,
    ) -> None:
        """synapse-pangea-chat#463: with "Course chats and sessions" off, a
        managed student who joins is still joined to Announcements, where
        only admins post. Introductions refuses them: recorded, not retried
        as an invite, not an error. Turning the switch back on joins them to
        Introductions."""
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        teacher, t_token = await self.teacher()
        student, s_token = await self.new_user("student")
        server = teacher.split(":", 1)[1]
        course = self.course(t_token)
        self.set_controls(course, t_token, protected=True)
        self.set_controls(course, t_token, in_course={"other_courses": False})
        announcements = self.default_chat(
            course, t_token, server, "announcementsChat", 50
        )
        introductions = self.default_chat(
            course, t_token, server, "introductionChat", 0
        )

        # The student joins the course: managed, and joined to Announcements.
        self.invite_and_join(course, t_token, student, s_token)
        self.membership_becomes(announcements, student, t_token, "join")
        refusal = (
            f"join of {student} in {introductions} refused by in_course.other_courses"
        )
        self.becomes(
            lambda: any(refusal in line for line in self.server_log()),
            True,
            "the Introductions refusal is recorded",
        )
        # No member event at all in Introductions: no invite was tried.
        member = self.call(
            "GET", self.state(introductions, "m.room.member", student), t_token
        )
        self.assertEqual(member.status_code, 404, member.text)
        # Nothing reported as a failure, so nothing sent to Sentry.
        self.assertFalse(
            [
                line
                for line in self.server_log()
                if "course_default_chats" in line
                and " failed for " in line
                and student in line
            ]
        )
        # In Announcements, the student reads but does not post; nor can
        # they join Introductions themselves.
        self.assertEqual(self.send(announcements, s_token).status_code, 403)
        self.refused(self.join(introductions, s_token), "in_course.other_courses")

        # Turned back on: joined to Introductions, posting there; still not
        # posting in Announcements, where only admins post.
        self.set_controls(course, t_token, in_course={"other_courses": True})
        self.membership_becomes(introductions, student, t_token, "join")
        self.assertEqual(self.send(introductions, s_token).status_code, 200)
        posted = self.send(announcements, s_token)
        self.assertEqual(posted.status_code, 403, posted.text)
        self.assertEqual(posted.json().get("errcode"), "M_FORBIDDEN", posted.text)
        self.assertNotIn(CONTROL, posted.json(), posted.text)

    async def test_graduation_lifts_the_block_in_courses_they_stayed_in(
        self,
    ) -> None:
        """A course the student was already in when they became managed stays
        theirs: blocked while other courses are off, never left, and theirs to
        take part in again once they graduate."""
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        teacher, t_token = await self.teacher()
        _, o_token = await self.teacher("otherteacher")
        student, s_token = await self.new_user("student")
        server = teacher.split(":", 1)[1]
        other = self.course(o_token)
        other_chat = self.chat(other, o_token, server)
        for room in (other, other_chat):
            self.ok("POST", f"/_matrix/client/v3/join/{quote(room)}", s_token, body={})
        course = self.course(t_token)
        self.set_controls(course, t_token, protected=True)
        self.invite_and_join(course, t_token, student, s_token)
        self.becomes(
            lambda: self.records(course, t_token).get(student, ("",))[0],
            "managed",
            "the student's record",
        )
        self.stays_joined([other, other_chat], student, o_token)
        self.refused(self.send(other_chat, s_token), "outside.other_courses")

        self.ok(
            "POST",
            P + "course_management/graduate",
            t_token,
            body={"room_id": course, "user_ids": [student]},
        )
        self.assertEqual(self.send(other_chat, s_token).status_code, 200)
        self.stays_joined([other, other_chat], student, o_token)

    async def test_graduation_end_to_end(self) -> None:
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        teacher, t_token = await self.teacher()
        other_teacher, ot_token = await self.teacher("otherteacher")
        student, s_token = await self.new_user("student")
        mate, m_token = await self.new_user("mate")
        outsider, o_token = await self.new_user("outsider")
        server = teacher.split(":", 1)[1]
        course = self.course(t_token)
        chat = self.chat(course, t_token, server)
        self.set_controls(course, t_token, protected=True)
        # A Protected course shares its students' analytics on joining, and
        # no admin turns that off.
        settings = self.state(course, "pangea.course_settings")
        self.assertEqual(
            self.ok("GET", settings, t_token), {"require_analytics_access": True}
        )
        resp = self.call(
            "PUT", settings, t_token, body={"require_analytics_access": False}
        )
        self.assertEqual(resp.status_code, 403, resp.text)
        for user, token in ((student, s_token), (mate, m_token)):
            self.invite_and_join(course, t_token, user, token)
        self.ok("POST", f"/_matrix/client/v3/join/{quote(chat)}", s_token, body={})
        # The student's app shares analytics with the teacher, unasked.
        analytics = self.ok(
            "POST",
            "/_matrix/client/v3/createRoom",
            s_token,
            body={"creation_content": {"type": "p.analytics"}},
        )["room_id"]
        self.share_analytics(course, analytics, s_token, teacher)
        self.refused(self.dm(s_token, outsider), "outside.dms")

        # Only a course admin graduates.
        one = {"room_id": course, "user_ids": [student]}
        resp = self.call("POST", P + "course_management/graduate", m_token, body=one)
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual(
            self.ok("POST", P + "course_management/graduate", t_token, body=one),
            {"graduated": [student]},
        )
        self.membership_becomes(analytics, teacher, s_token, "leave")
        # The controls are lifted.
        self.assertEqual(self.dm(s_token, outsider).status_code, 200)
        elsewhere = self.course(o_token)
        self.assertEqual(self.join(elsewhere, s_token).status_code, 200)
        # The course's history is readable, not changeable; still a member.
        for _ in range(100):
            if self.send(chat, s_token).status_code == 403:
                break
            time.sleep(0.1)
        else:
            self.fail("the graduate can still send in the course chat")
        self.ok(
            "GET",
            f"/_matrix/client/v3/rooms/{quote(chat)}/messages",
            s_token,
            params={"dir": "b"},
        )
        self.membership_becomes(course, student, t_token, "join")
        self.assertIn((student, "graduated", "invite"), self.ledger(course, t_token))
        # The app shows the graduation once.
        mine = self.ok("GET", P + "course_management/mine", s_token)
        self.assertEqual(mine["courses"], [])
        self.assertEqual([g["room_id"] for g in mine["graduations"]], [course])
        self.assertEqual([g["graduated_by"] for g in mine["graduations"]], [teacher])
        self.ok(
            "POST",
            P + "course_management/graduation_seen",
            s_token,
            body={"room_id": course},
        )
        mine = self.ok("GET", P + "course_management/mine", s_token)
        self.assertEqual(mine["graduations"], [])

        # Joining the course again manages again.
        self.ok(
            "POST", f"/_matrix/client/v3/rooms/{quote(course)}/leave", s_token, body={}
        )
        self.invite_and_join(course, t_token, student, s_token)
        self.becomes(
            lambda: self.records(course, t_token)[student][0],
            "managed",
            "the rejoined student's record",
        )
        self.refused(self.dm(s_token, outsider), "outside.dms")
        # They send in the course's chat again, and share analytics again.
        for _ in range(100):
            if self.send(chat, s_token).status_code == 200:
                break
            time.sleep(0.1)
        else:
            self.fail("the student managed again still cannot send in the chat")
        self.share_analytics(course, analytics, s_token, teacher)

        # Managed by a second Protected course too; graduating the whole class
        # of the first leaves the second's controls in place.
        second = self.course(ot_token)
        self.set_controls(
            second, ot_token, protected=True, outside={"other_courses": True}
        )
        self.set_controls(course, t_token, outside={"other_courses": True})
        self.invite_and_join(second, ot_token, student, s_token)
        self.assertEqual(
            self.ok(
                "POST",
                P + "course_management/graduate",
                t_token,
                body={"room_id": course, "all": True},
            ),
            {"graduated": sorted([mate, student])},
        )
        self.assertEqual(self.dm(m_token, outsider).status_code, 200)
        self.becomes(
            lambda: [
                c["room_id"]
                for c in self.ok("GET", P + "course_management/mine", s_token)[
                    "courses"
                ]
            ],
            [second],
            "the student's managing courses",
        )
        self.refused(self.dm(s_token, outsider), "outside.dms")

    async def test_a_managed_student_shares_analytics_unasked(self) -> None:
        """Being managed shares the student's analytics with the course's
        admins, with no step in the student's app, and with an admin added
        later; graduation takes back that share and keeps one the student gave
        themselves, by allowing a request."""
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        teacher, t_token = await self.teacher()
        coteacher, c_token = await self.new_user("coteacher")
        late, l_token = await self.new_user("late")
        early, e_token = await self.new_user("early")
        student, s_token = await self.new_user("student")
        course = self.course(t_token, {"uuid": "p", "l2": "es"})
        early_analytics = self.analytics_room(early, e_token)
        analytics = self.analytics_room(student, s_token)

        # Before the course is Protected, a co-teacher asks the early member,
        # who allows it.
        self.invite_and_join(course, t_token, early, e_token)
        self.invite_and_join(course, t_token, coteacher, c_token)
        self.make_admin(course, t_token, coteacher)
        self.ok(
            "POST",
            f"/_matrix/client/v3/knock/{quote(early_analytics)}",
            c_token,
            body={"reason": course},
        )
        self.ok(
            "POST",
            P + "grant_instructor_analytics_access",
            e_token,
            body={
                "mx_course_id": course,
                "mx_analytics_room_id": early_analytics,
                "mx_instructor_id": coteacher,
            },
        )
        # Allowing a request shares with the course's teachers too.
        for user in (coteacher, teacher):
            self.membership_becomes(early_analytics, user, e_token, "join")
        # A request still pending when management starts is no allowed one.
        self.ok(
            "POST", f"/_matrix/client/v3/knock/{quote(analytics)}", t_token, body={}
        )

        self.set_controls(course, t_token, protected=True)
        # A join the server makes: no grant from the student's app.
        self.invite_and_join(course, t_token, student, s_token)
        self.membership_becomes(analytics, teacher, s_token, "join")
        self.membership_becomes(analytics, coteacher, s_token, "join")

        # A teacher made an admin later gets access too, without asking.
        self.invite_and_join(course, t_token, late, l_token)
        self.make_admin(course, t_token, late)
        for room, token in ((early_analytics, e_token), (analytics, s_token)):
            self.membership_becomes(room, late, token, "join")
        # One made an admin while only invited gets it on joining (#447).
        invited, i_token = await self.new_user("invited")
        self.ok(
            "POST",
            f"/_matrix/client/v3/rooms/{quote(course)}/invite",
            t_token,
            body={"user_id": invited},
        )
        self.make_admin(course, t_token, invited)
        self.ok("POST", f"/_matrix/client/v3/join/{quote(course)}", i_token, body={})
        for room, token in ((early_analytics, e_token), (analytics, s_token)):
            self.membership_becomes(room, invited, token, "join")

        self.ok(
            "POST",
            P + "course_management/graduate",
            t_token,
            body={"room_id": course, "user_ids": [early, student]},
        )
        # Graduation takes back what being managed shared, whenever.
        for user in (teacher, coteacher, late, invited):
            self.membership_becomes(analytics, user, s_token, "leave")
        # The early member shared with the course themselves: every admin
        # stays, one added since included (synapse#482).
        for user in (teacher, coteacher, late, invited):
            self.stays(early_analytics, user, e_token, "join")

    async def test_an_analytics_room_linked_to_another_course(self) -> None:
        """The app links a student's analytics room into every course they
        are in. Once a Protected course manages them, that room is still
        theirs (synapse-pangea-chat#438): the managing admin is added, their
        uploads are kept, and nobody outside their courses gets in."""
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )
        teacher, t_token = await self.teacher()
        other_teacher, o_token = await self.new_user("other_teacher")
        student, s_token = await self.new_user("student")
        outsider, _ = await self.new_user("outsider")
        server = teacher.split(":", 1)[1]

        # Already in an ordinary course, which the analytics room is linked to.
        other = self.course(o_token, {"uuid": "o", "l2": "es"})
        self.ok("POST", f"/_matrix/client/v3/join/{quote(other)}", s_token, body={})
        analytics = self.analytics_room(student, s_token)
        self.ok(
            "PUT",
            self.state(analytics, "m.space.parent", other),
            s_token,
            body={"via": [server]},
        )
        self.ok(
            "PUT",
            self.state(other, "m.space.child", analytics),
            o_token,
            body={"via": [server]},
        )

        course = self.course(t_token, {"uuid": "p", "l2": "es"})
        self.set_controls(course, t_token, protected=True)
        self.invite_and_join(course, t_token, student, s_token)

        # The share at management start adds the managing admin.
        self.membership_becomes(analytics, teacher, s_token, "join")
        upload = self.send(analytics, s_token, "pangea.construct")
        self.assertEqual(upload.status_code, 200, upload.text)
        # The other course's teacher: allowed while pangeachat/.github#1039
        # is open (OTHER_COURSE_TEACHERS_SEE_ANALYTICS).
        invited = self.call(
            "POST",
            f"/_matrix/client/v3/rooms/{quote(analytics)}/invite",
            s_token,
            {"user_id": other_teacher},
        )
        self.assertEqual(invited.status_code, 200, invited.text)
        # Anyone else is refused: the room is no back channel.
        self.refused(
            self.call(
                "POST",
                f"/_matrix/client/v3/rooms/{quote(analytics)}/invite",
                s_token,
                {"user_id": outsider},
            ),
            "outside.dms",
        )
        # The other course's own chats stay refused, as before.
        self.refused(self.send(other, s_token), "outside.other_courses")


class TestProtectedModerationE2E(ProtectedE2E):
    """A managed student's flags reach the Protected course from any chat;
    everyone else's, and every report, stay with the chat's own course. Its
    own class: the moderation config is a homeserver of its own."""

    moderation: MockModerationServer

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.moderation = MockModerationServer().start()
        cls.addClassCleanup(cls.moderation.stop)

    def flag(self, room: str, token: str) -> str:
        sent = self.call(
            "PUT",
            f"/_matrix/client/v3/rooms/{quote(room)}/send/m.room.message/"
            f"t{time.monotonic_ns()}",
            token,
            body={"msgtype": "m.text", "body": "FLAGME you are awful"},
        )
        self.assertEqual(sent.status_code, 200, sent.text)
        return str(sent.json()["event_id"])

    def course_ids(self, incident_id: str, where: str = "incident_id") -> List[str]:
        """The row's stored courses, once it is written; ``where`` names the
        column ``incident_id`` is matched to (a block has no event, so it is
        found by its room)."""
        query = "SELECT course_ids FROM pangea_safety_incidents WHERE "
        query += (
            "room_id = %s AND action = 'blocked'"
            if where == "room"
            else ("incident_id = %s")
        )
        conn = psycopg2.connect(self.database_url)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                for _ in range(120):
                    cur.execute(query, (incident_id,))
                    row = cur.fetchone()
                    if row is not None:
                        return list(json.loads(row[0]))
                    time.sleep(0.5)
        finally:
            conn.close()
        self.fail(f"{incident_id} was never written")

    async def test_a_managed_students_flags_reach_the_protected_course(
        self,
    ) -> None:
        moderation = {
            "tier1_enabled": True,
            "tier2_enabled": True,
            "choreo_base_url": self.moderation.base_url,
            "choreo_access_token": "syt_mock_service_token",
        }
        await self.homeserver(
            module_config={**self.config(), "moderation": moderation},
            synapse_config_overrides=LIMITS,
        )
        teacher, t_token = await self.teacher()
        student, s_token = await self.new_user("student")
        mate, m_token = await self.new_user("mate")
        _, o_token = await self.new_user("outsider")
        server = teacher.split(":", 1)[1]
        other = self.course(o_token)
        other_chat = self.chat(other, o_token, server)
        course = self.course(t_token)
        course_chat = self.chat(course, t_token, server)
        self.set_controls(
            course, t_token, protected=True, outside={"other_courses": True}
        )
        for user, token in ((student, s_token), (mate, m_token)):
            self.invite_and_join(course, t_token, user, token)
        for room in (course_chat, other, other_chat):
            self.ok("POST", f"/_matrix/client/v3/join/{quote(room)}", s_token, body={})
        dm = self.ok(
            "POST",
            "/_matrix/client/v3/createRoom",
            s_token,
            body={"preset": "private_chat", "is_direct": True, "invite": [mate]},
        )["room_id"]
        self.ok("POST", f"/_matrix/client/v3/join/{quote(dm)}", m_token, body={})

        in_other = self.flag(other_chat, s_token)
        in_dm = self.flag(dm, s_token)
        in_course = self.flag(course_chat, s_token)
        by_outsider = self.flag(other_chat, o_token)
        # A phone number is blocked before send, in any chat (.github#799).
        for room in (dm, course_chat):
            blocked = self.call(
                "PUT",
                f"/_matrix/client/v3/rooms/{quote(room)}/send/m.room.message/"
                f"{uuid.uuid4()}",
                s_token,
                body={"msgtype": "m.text", "body": "text me at 415-555-2671"},
            )
            self.assertEqual(blocked.status_code, 403, blocked.text)
        report = self.ok(
            "POST",
            P + "report",
            m_token,
            body={
                "report_id": str(uuid.uuid4()),
                "room_id": dm,
                "event_id": in_dm,
                "reason": "rude",
            },
        )["incident_id"]
        # A report about them in another course's chat reaches both.
        elsewhere = self.ok(
            "POST",
            P + "report",
            o_token,
            body={
                "report_id": str(uuid.uuid4()),
                "room_id": other_chat,
                "event_id": in_other,
                "reason": "rude",
            },
        )["incident_id"]

        self.assertEqual(self.course_ids(f"mod:{in_other}"), [other, course])
        self.assertEqual(self.course_ids(f"mod:{in_dm}"), [course])
        self.assertEqual(self.course_ids(f"mod:{in_course}"), [course])
        self.assertEqual(self.course_ids(f"mod:{by_outsider}"), [other])
        # A report in a DM goes only to the Protected course managing the
        # reported student (Will on synapse#450), and one in another course's
        # chat to that course and theirs.
        self.assertEqual(self.course_ids(report), [course])
        self.assertEqual(self.course_ids(elsewhere), [other, course])
        # A block reaches the Protected course from a DM, and once from its own chat.
        self.assertEqual(self.course_ids(dm, where="room"), [course])
        self.assertEqual(self.course_ids(course_chat, where="room"), [course])
        # Read back as the Protected course's admin sees it.
        listed = self.ok(
            "GET", P + "safety_incidents", t_token, params={"space_id": course}
        )["incidents"]
        self.assertEqual(
            sorted(str(i["event_id"]) for i in listed),
            sorted(
                str(e)
                for e in [in_other, in_other, in_dm, in_dm, in_course, None, None]
            ),
        )
