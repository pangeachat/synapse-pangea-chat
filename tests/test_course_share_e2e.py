"""A student shares with a COURSE (#482), against a real Synapse: every admin
of the course is in the student's analytics room whenever they became one, and
out once they are not, unless another course they run shares the student too."""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import quote

import psycopg2
import requests

from tests.test_protected_courses_e2e import LIMITS, P, ProtectedE2E

SHARE = "pangea.course_share"
STUDENTS = 120
CLASS = 12


class _TwoCourses(NamedTuple):
    """Two courses with their owners, someone who runs both, and a student of
    both with their analytics room."""

    x: str
    x_owner: str
    y: str
    y_owner: str
    both: str
    b_token: str
    student: str
    s_token: str
    room: str


class _CourseShare(ProtectedE2E):
    """The steps these tests share; no tests of its own."""

    def tearDown(self) -> None:
        stopped = [line for line in self.server_log() if "follower stopped" in line]
        super().tearDown()
        self.assertEqual(stopped, [])

    def owned_course(self, owner: str, token: str, requires: bool = False) -> str:
        """A Spanish course whose owner stands above its admins, as the app
        makes one, so they can remove or lower an admin."""
        course = self.ok(
            "POST",
            "/_matrix/client/v3/createRoom",
            token,
            body={
                "preset": "public_chat",
                "power_level_content_override": {"users": {owner: 150}},
                "creation_content": {"type": "m.space"},
                "initial_state": [
                    {
                        "type": kind,
                        "state_key": "",
                        "content": content,
                    }
                    for kind, content in (
                        ("pangea.course_plan", {"uuid": "p", "l2": "es"}),
                        (
                            "pangea.course_settings",
                            {"require_analytics_access": requires},
                        ),
                    )
                ],
            },
        )["room_id"]
        return course

    async def admin(self, name: str, *courses: Tuple[str, str]) -> Tuple[str, str]:
        """A new admin of each (course, its owner's token)."""
        user, token = await self.new_user(name)
        for course, owner_token in courses:
            self.enter(course, token)
            self.make_admin(course, owner_token, user)
        return user, token

    async def student(self, name: str, *courses: str) -> Tuple[str, str, str]:
        """(user, token, analytics room), in each course."""
        user, token = await self.new_user(name)
        room = self.analytics_room(user, token)
        for course in courses:
            self.enter(course, token)
        return user, token, room

    def enter(self, room: str, token: str) -> None:
        self.ok("POST", f"/_matrix/client/v3/join/{quote(room)}", token, body={})

    def leave(self, room: str, token: str) -> None:
        self.ok("POST", f"/_matrix/client/v3/rooms/{quote(room)}/leave", token, body={})

    def remove(self, room: str, token: str, user: str) -> None:
        self.ok(
            "POST",
            f"/_matrix/client/v3/rooms/{quote(room)}/kick",
            token,
            body={"user_id": user},
        )

    def level(self, course: str, token: str, user: str) -> int:
        levels = self.ok("GET", self.state(course, "m.room.power_levels"), token)
        return levels["users"].get(user, 0)

    def set_level(self, course: str, token: str, user: str, level: int) -> None:
        levels = self.ok("GET", self.state(course, "m.room.power_levels"), token)
        levels["users"][user] = level
        self.ok("PUT", self.state(course, "m.room.power_levels"), token, body=levels)

    def allow(self, course: str, room: str, token: str, *asker: str) -> None:
        """The student taps Allow on ``asker``'s (user, token) request."""
        user, a_token = asker
        path = f"/_matrix/client/v3/knock/{quote(room)}"
        self.ok("POST", path, a_token, body={"reason": course})
        self.answer_yes(course, room, token, user)

    def grant(
        self, course: str, room: str, token: str, asker: str
    ) -> requests.Response:
        body = {
            "mx_course_id": course,
            "mx_analytics_room_id": room,
            "mx_instructor_id": asker,
        }
        return self.call(
            "POST", P + "grant_instructor_analytics_access", token, body=body
        )

    def answer_yes(self, course: str, room: str, token: str, asker: str) -> None:
        got = self.grant(course, room, token, asker)
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(got.json()["errors"], [])

    def answer_no(self, course: str, room: str, token: str) -> None:
        body = {"mx_course_id": course, "mx_analytics_room_id": room}
        self.ok("POST", P + "deny_analytics_access", token, body=body)

    def ask(self, course: str, token: str, student: str) -> requests.Response:
        """An admin asks for the student's analytics, for this course."""
        body = {"mx_course_id": course, "mx_student_id": student}
        return self.call("POST", P + "request_analytics_access", token, body=body)

    def asked(self, course: str, token: str, student: str) -> str:
        got = self.ask(course, token, student)
        self.assertEqual(got.status_code, 200, got.text)
        return got.json()["status"]

    def old_share(self, room: str, token: str, teacher: Tuple[str, str]) -> None:
        """A teacher let in before the record existed: the student's invite,
        accepted, and nothing written down."""
        self.invite_and_join(room, token, teacher[0], teacher[1])

    def record(self, course: str, room: str, token: str) -> Optional[Dict[str, Any]]:
        got = self.call("GET", self.state(room, SHARE, course), token)
        return got.json() if got.status_code == 200 else None

    def all_become(
        self, room: str, token: str, users: Sequence[str], want: str
    ) -> None:
        for user in users:
            self.membership_becomes(room, user, token, want)

    def member_event(self, room: str, user: str, token: str) -> str:
        path = f"{self.state(room, 'm.room.member', user)}?format=event"
        return self.ok("GET", path, token)["event_id"]

    def delete(self, course: str, token: str) -> requests.Response:
        return self.call("POST", P + "delete_room", token, body={"room_id": course})

    def never_in(self, room: str, user: str, token: str) -> None:
        got = self.call("GET", self.state(room, "m.room.member", user), token)
        self.assertEqual(got.status_code, 404, got.text)


class TestCourseShareE2E(_CourseShare):
    async def start(self) -> None:
        await self.homeserver(
            module_config=self.config(), synapse_config_overrides=LIMITS
        )

    async def test_an_admins_place_follows_their_role(self) -> None:
        """One Allow lets in every admin, one added later too. An admin who
        left, was removed or was lowered is out; made an admin again, they
        are back with nothing asked of the student."""
        await self.start()
        owner, o_token = await self.new_user("owner")
        course = self.owned_course(owner, o_token)
        teacher, t_token = await self.admin("teacher", (course, o_token))
        student, s_token, room = await self.student("student", course)
        self.allow(course, room, s_token, teacher, t_token)
        self.all_become(room, s_token, [owner, teacher], "join")
        self.assertEqual(self.record(course, room, s_token), {"by": "allowed"})

        late, l_token = await self.admin("late", (course, o_token))
        self.membership_becomes(room, late, s_token, "join")

        # Leaves, and comes back a Member.
        self.leave(course, t_token)
        self.membership_becomes(room, teacher, s_token, "leave")
        left = self.member_event(room, teacher, s_token)
        self.enter(course, t_token)
        # Their old role is live until rejoin_as_member lowers it, and lets
        # them in nowhere: the student's room still holds the same leave.
        self.becomes(lambda: self.level(course, o_token, teacher), 0, "their level")
        self.stays(room, teacher, s_token, "leave")
        self.assertEqual(self.member_event(room, teacher, s_token), left)
        self.make_admin(course, o_token, teacher)
        self.membership_becomes(room, teacher, s_token, "join")

        # Lowered, and removed.
        self.set_level(course, o_token, teacher, 0)
        self.remove(course, o_token, late)
        self.all_become(room, s_token, [teacher, late], "leave")
        self.stays(room, owner, s_token, "join")
        # A teacher's removal of the student ends nothing.
        self.remove(course, o_token, student)
        self.stays(room, owner, s_token, "join")
        self.assertEqual(self.record(course, room, s_token), {"by": "allowed"})

    async def test_a_level_everyone_has_lets_no_one_in(self) -> None:
        """With admin as the course's default level, a student who joins is at
        it too. Only those named at admin are let in, and out once unnamed."""
        await self.start()
        owner, o_token = await self.new_user("owner")
        course = self.owned_course(owner, o_token)
        named, _ = await self.admin("named", (course, o_token))
        _, s_token, room = await self.student("student", course)
        self.allow(course, room, s_token, owner, o_token)
        self.all_become(room, s_token, [owner, named], "join")

        levels = self.ok("GET", self.state(course, "m.room.power_levels"), o_token)
        levels["users_default"] = 100
        self.ok("PUT", self.state(course, "m.room.power_levels"), o_token, body=levels)
        other, _, _ = await self.student("other", course)
        # Followed after the join above.
        late, _ = await self.admin("late", (course, o_token))
        self.membership_becomes(room, late, s_token, "join")
        self.never_in(room, other, s_token)

        del levels["users"][named]
        self.ok("PUT", self.state(course, "m.room.power_levels"), o_token, body=levels)
        self.all_become(room, s_token, [named, late], "leave")
        self.stays(room, owner, s_token, "join")

    async def test_an_assistant_is_let_in_by_name(self) -> None:
        """Below admin, the one who asked is named on the record. The name
        comes off once they are an admin, or have left the course."""
        await self.start()
        owner, o_token = await self.new_user("owner")
        course = self.owned_course(owner, o_token)
        raised, r_token = await self.new_user("raised")
        leaver, l_token = await self.new_user("leaver")
        for token in (r_token, l_token):
            self.enter(course, token)
        _, s_token, room = await self.student("student", course)
        for asker in ((raised, r_token), (leaver, l_token)):
            self.allow(course, room, s_token, *asker)
        self.all_become(room, s_token, [owner, raised, leaver], "join")
        self.assertEqual(
            self.record(course, room, s_token),
            {"by": "allowed", "also": sorted([raised, leaver])},
        )

        self.make_admin(course, o_token, raised)
        self.becomes(
            lambda: self.record(course, room, s_token),
            {"by": "allowed", "also": [leaver]},
            "the record without the new admin's name",
        )
        self.set_level(course, o_token, raised, 0)
        self.leave(course, l_token)
        self.all_become(room, s_token, [raised, leaver], "leave")
        self.becomes(
            lambda: self.record(course, room, s_token),
            {"by": "allowed"},
            "the record without the leaver's name",
        )
        self.enter(course, l_token)
        self.stays(room, leaver, s_token, "leave")

    async def test_only_the_module_writes_the_record(self) -> None:
        """Neither a teacher in the room nor the student can forge one: it
        would put a course's admins into a room."""
        await self.start()
        owner, o_token = await self.new_user("owner")
        course = self.owned_course(owner, o_token)
        other = self.owned_course(owner, o_token)
        _, s_token, room = await self.student("student", course)
        self.old_share(room, s_token, (owner, o_token))
        for token in (o_token, s_token):
            for target in (course, other):
                got = self.call(
                    "PUT", self.state(room, SHARE, target), token, {"by": "allowed"}
                )
                self.assertEqual(got.status_code, 403, got.text)
                self.assertIsNone(self.record(target, room, s_token))

    async def test_a_share_is_with_one_course(self) -> None:
        """Sharing with Y gives X's admin nothing. Someone who runs both keeps
        their place until neither course they run shares the student."""
        await self.start()
        x_owner, x_token = await self.new_user("xowner")
        y_owner, y_token = await self.new_user("yowner")
        x = self.owned_course(x_owner, x_token)
        y = self.owned_course(y_owner, y_token)
        both, b_token = await self.admin("both", (x, x_token), (y, y_token))
        _, s_token, room = await self.student("student", x, y)
        self.allow(y, room, s_token, y_owner, y_token)
        self.all_become(room, s_token, [y_owner, both], "join")
        # X's own changes give its admins nothing either.
        x_late, _ = await self.admin("xlate", (x, x_token))
        y_late, _ = await self.admin("ylate", (y, y_token))
        self.membership_becomes(room, y_late, s_token, "join")
        for user in (x_owner, x_late):
            self.never_in(room, user, s_token)

        self.allow(x, room, s_token, x_owner, x_token)
        self.all_become(room, s_token, [x_owner, x_late], "join")
        self.remove(y, y_token, both)
        self.stays(room, both, s_token, "join")
        # The student leaves X: its admins are out, Y's stay.
        self.leave(x, s_token)
        self.all_become(room, s_token, [x_owner, x_late, both], "leave")
        self.assertEqual(self.record(x, room, s_token), {})
        for user in (y_owner, y_late):
            self.stays(room, user, s_token, "join")
        # Coming back shares nothing by itself.
        self.enter(x, s_token)
        self.stays(room, x_owner, s_token, "leave")

    async def two_courses(self) -> _TwoCourses:
        await self.start()
        x_owner, x_token = await self.new_user("xowner")
        y_owner, y_token = await self.new_user("yowner")
        x = self.owned_course(x_owner, x_token)
        y = self.owned_course(y_owner, y_token)
        both, b_token = await self.admin("both", (x, x_token), (y, y_token))
        student, s_token, room = await self.student("student", x, y)
        return _TwoCourses(
            x, x_owner, y, y_owner, both, b_token, student, s_token, room
        )

    async def test_a_request_is_for_one_course(self) -> None:
        """#491: someone who sees the student through X asks for Y, and what
        the student answers is about Y alone."""
        t = await self.two_courses()
        self.allow(t.x, t.room, t.s_token, t.both, t.b_token)
        self.all_become(t.room, t.s_token, [t.both, t.x_owner], "join")

        self.assertEqual(self.asked(t.x, t.b_token, t.student), "shared")
        for _ in range(2):
            self.assertEqual(self.asked(t.y, t.b_token, t.student), "requested")
        self.assertEqual(self.record(t.y, t.room, t.s_token), {"asked": [t.both]})
        self.answer_no(t.y, t.room, t.s_token)
        self.assertEqual(self.record(t.y, t.room, t.s_token), {})
        self.stays(t.room, t.both, t.s_token, "join")
        self.assertEqual(self.record(t.x, t.room, t.s_token), {"by": "allowed"})
        self.never_in(t.room, t.y_owner, t.s_token)

        self.assertEqual(self.asked(t.y, t.b_token, t.student), "requested")
        self.answer_yes(t.y, t.room, t.s_token, t.both)
        self.membership_becomes(t.room, t.y_owner, t.s_token, "join")
        # Denying what is shared changes nothing.
        self.answer_no(t.y, t.room, t.s_token)
        self.assertEqual(self.record(t.y, t.room, t.s_token), {"by": "allowed"})

    async def test_an_older_app_answers_a_request(self) -> None:
        """It shows only knocks, one for each person, and its Deny removes
        the knock."""
        t = await self.two_courses()
        for course in (t.x, t.y):
            self.assertEqual(self.asked(course, t.b_token, t.student), "requested")
        knock = self.ok("GET", self.state(t.room, "m.room.member", t.both), t.s_token)
        self.assertEqual((knock["membership"], knock["reason"]), ("knock", t.x))
        self.remove(t.room, t.s_token, t.both)
        for _ in range(100):
            if self.record(t.x, t.room, t.s_token) == {}:
                break
            await asyncio.sleep(0.1)
        self.assertEqual(self.record(t.x, t.room, t.s_token), {})
        self.assertEqual(self.record(t.y, t.room, t.s_token), {"asked": [t.both]})

        # Asked again, there is a knock again for the older app to allow.
        self.assertEqual(self.asked(t.x, t.b_token, t.student), "requested")
        self.membership_becomes(t.room, t.both, t.s_token, "knock")
        self.answer_yes(t.x, t.room, t.s_token, t.both)
        self.all_become(t.room, t.s_token, [t.both, t.x_owner], "join")
        self.never_in(t.room, t.y_owner, t.s_token)

    async def test_who_may_ask_and_who_may_deny(self) -> None:
        t = await self.two_courses()
        outsider, o_token = await self.new_user("outsider")
        for token in (t.s_token, o_token):
            got = self.ask(t.x, token, t.student)
            self.assertEqual(got.status_code, 403, got.text)
        no_room, n_token = await self.new_user("noroom")
        self.enter(t.x, n_token)
        for person, errcode in (
            (t.x_owner, "ORG.PANGEA.NOT_A_STUDENT"),
            (outsider, "ORG.PANGEA.NOT_A_STUDENT"),
            (no_room, "ORG.PANGEA.NO_ANALYTICS_ROOM"),
        ):
            got = self.ask(t.x, t.b_token, person)
            self.assertEqual((got.status_code, got.json()["errcode"]), (404, errcode))
        # A knock an older dashboard sent, naming Y, with no record.
        self.ok(
            "POST",
            f"/_matrix/client/v3/knock/{quote(t.room)}",
            t.b_token,
            body={"reason": t.y},
        )
        body = {"mx_course_id": t.y, "mx_analytics_room_id": t.room}
        for token in (t.b_token, o_token):
            got = self.call("POST", P + "deny_analytics_access", token, body=body)
            self.assertEqual(got.status_code, 404, got.text)
        # It is no request for X, to allow or to deny.
        got = self.grant(t.x, t.room, t.s_token, t.both)
        self.assertEqual(got.status_code, 403, got.text)
        self.answer_no(t.x, t.room, t.s_token)
        self.stays(t.room, t.both, t.s_token, "knock")
        self.answer_no(t.y, t.room, t.s_token)
        self.membership_becomes(t.room, t.both, t.s_token, "leave")

    async def test_a_teacher_the_student_blocked_cannot_ask(self) -> None:
        """They are refused as anyone who may not ask is, and the student sees
        nothing of it, on the record or as a knock."""
        t = await self.two_courses()
        self.ok(
            "PUT",
            f"/_matrix/client/v3/user/{quote(t.student)}/account_data/"
            "m.ignored_user_list",
            t.s_token,
            body={"ignored_users": {t.both: {}}},
        )
        got = self.ask(t.x, t.b_token, t.student)
        self.assertEqual(got.status_code, 403, got.text)
        self.assertEqual(got.json(), self.ask(t.x, t.s_token, t.student).json())
        self.assertIsNone(self.record(t.x, t.room, t.s_token))
        self.never_in(t.room, t.both, t.s_token)

    async def test_a_course_with_its_plan_emptied(self) -> None:
        """Its students share with it still, so its people are followed as in
        any course. A join shares nothing: it names no language to share."""
        await self.start()
        owner, o_token = await self.new_user("owner")
        course = self.owned_course(owner, o_token, requires=True)
        admin, a_token = await self.admin("admin", (course, o_token))
        _, s_token, room = await self.student("student", course)
        _, l_token, left_room = await self.student("leaver", course)
        for token, shared in ((s_token, room), (l_token, left_room)):
            self.all_become(shared, token, [owner, admin], "join")
        self.ok("PUT", self.state(course, "pangea.course_plan"), o_token, body={})

        with self.subTest("a student joins"):
            _, j_token, joiner_room = await self.student("joiner", course)
        with self.subTest("an admin leaves"):
            self.leave(course, a_token)
            self.membership_becomes(room, admin, s_token, "leave")
            self.stays(room, owner, s_token, "join")
            # Followed after the join above.
            self.assertIsNone(self.record(course, joiner_room, j_token))
            self.never_in(joiner_room, owner, j_token)
        with self.subTest("a student leaves"):
            self.leave(course, l_token)
            self.membership_becomes(left_room, owner, l_token, "leave")
            self.assertEqual(self.record(course, left_room, l_token), {})
        with self.subTest("the course is deleted"):
            got = self.delete(course, o_token)
            self.assertEqual(got.status_code, 200, got.text)
            self.membership_becomes(room, owner, s_token, "leave")
            self.assertEqual(self.record(course, room, s_token), {})

    async def test_an_old_course_is_caught_up(self) -> None:
        """Shares from before the record are written down the first time a
        change touches the student's room, the admin just removed counting as
        the proof."""
        await self.start()
        owner, o_token = await self.new_user("owner")
        course = self.owned_course(owner, o_token)
        other = self.owned_course(owner, o_token)
        only = await self.admin("only", (course, o_token), (other, o_token))
        _, s_token, room = await self.student("student", course, other)
        _, a_token, a_room = await self.student("another", course)
        _, u_token, unshared = await self.student("unshared", course)
        for shared, token in ((room, s_token), (a_room, a_token)):
            self.old_share(shared, token, only)

        # A newly made admin gets every student who had shared, only those.
        late, _ = await self.admin("late", (course, o_token))
        self.membership_becomes(a_room, late, a_token, "join")
        self.membership_becomes(room, late, s_token, "join")
        for kept in (course, other):
            self.assertEqual(self.record(kept, room, s_token), {"by": "allowed"})
        self.never_in(unshared, late, u_token)
        self.assertIsNone(self.record(course, unshared, u_token))

        # An admin of both courses loses one: kept through the other.
        self.set_level(course, o_token, only[0], 0)
        self.membership_becomes(a_room, only[0], a_token, "leave")
        self.stays(room, only[0], s_token, "join")

    async def test_removing_the_only_admin_let_in_keeps_the_share(self) -> None:
        """An old course whose only admin with access is removed, or leaves:
        its other admins get those students."""
        await self.start()
        for how in ("removed", "leaves"):
            owner, o_token = await self.new_user(f"owner{how}")
            course = self.owned_course(owner, o_token)
            only = await self.admin(f"only{how}", (course, o_token))
            student, s_token, room = await self.student(f"student{how}", course)
            self.old_share(room, s_token, only)
            if how == "removed":
                self.remove(course, o_token, only[0])
            else:
                self.leave(course, only[1])
            self.membership_becomes(room, only[0], s_token, "leave")
            self.membership_becomes(room, owner, s_token, "join")
            self.assertEqual(self.record(course, room, s_token), {"by": "allowed"})

    async def test_leaving_an_old_course_ends_an_unwritten_share(self) -> None:
        """The student leaves a course whose admin was let in before the
        record: the admin is out, and the record says the share ended."""
        await self.start()
        owner, o_token = await self.new_user("owner")
        course = self.owned_course(owner, o_token)
        _, s_token, room = await self.student("student", course)
        self.old_share(room, s_token, (owner, o_token))
        self.leave(course, s_token)
        self.membership_becomes(room, owner, s_token, "leave")
        self.assertEqual(self.record(course, room, s_token), {})

    async def test_an_old_protected_course(self) -> None:
        """Before the record, an Allow left its mark on the invitation: that
        share outlives graduation, one being managed gave does not. A
        suspended student is no exception for a new admin."""
        await self.start()
        teacher, t_token = await self.teacher()
        course = self.course(t_token, {"uuid": "p", "l2": "es"})
        people = {}
        for name in ("allowed", "managed"):
            people[name] = await self.new_user(name)
            self.invite_and_join(course, t_token, *people[name])
        self.set_controls(course, t_token, protected=True)
        students = {}
        for name, (user, token) in people.items():
            self.ok(
                "POST",
                P + "course_management/answer",
                token,
                body={"room_id": course, "accept": True},
            )
            # A room made since they were managed, so nothing is recorded yet.
            room = self.analytics_room(user, token)
            students[name] = (user, token, room)
            mark = {"org.pangea.analytics_allowed": True} if name == "allowed" else {}
            self.ok(
                "PUT",
                self.state(room, "m.room.member", teacher),
                token,
                body={"membership": "invite", **mark},
            )
            self.enter(room, t_token)
        self.ok(
            "POST",
            P + "course_management/suspend",
            t_token,
            body={
                "room_id": course,
                "user_id": students["managed"][0],
                "suspended": True,
            },
        )
        late, l_token = await self.new_user("late")
        self.invite_and_join(course, t_token, late, l_token)
        self.make_admin(course, t_token, late)
        for name, (_, token, room) in students.items():
            self.membership_becomes(room, late, token, "join")
            self.assertEqual(self.record(course, room, token), {"by": name})

        self.ok(
            "POST",
            P + "course_management/graduate",
            t_token,
            body={"room_id": course, "all": True},
        )
        _, token, room = students["managed"]
        self.all_become(room, token, [teacher, late], "leave")
        _, token, room = students["allowed"]
        for user in (teacher, late):
            self.stays(room, user, token, "join")


class TestCourseShareScaleE2E(_CourseShare):
    """A whole class, with Synapse's own limit of 10 joins at once and then
    one every 10 seconds per person left in place: only how fast a class may
    enter one course is raised."""

    async def start(self) -> None:
        await self.homeserver(
            module_config=self.config(),
            synapse_config_overrides={
                "rc_joins_per_room": {"per_second": 9999, "burst_count": 9999}
            },
        )

    def rooms_of(self, user: str, rooms: Sequence[str]) -> int:
        conn = psycopg2.connect(self.database_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM local_current_membership WHERE user_id = %s"
                    " AND membership = 'join' AND room_id = ANY(%s)",
                    (user, list(rooms)),
                )
                return int(cur.fetchone()[0])
        finally:
            conn.close()

    def members(self, course: str) -> int:
        conn = psycopg2.connect(self.database_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM local_current_membership"
                    " WHERE room_id = %s AND membership = 'join'",
                    (course,),
                )
                return int(cur.fetchone()[0])
        finally:
            conn.close()

    async def in_rooms(self, user: str, rooms: Sequence[str], want: int) -> float:
        """The seconds until ``user`` is in ``want`` of ``rooms``."""
        started = time.monotonic()
        while time.monotonic() - started < 240:
            if self.rooms_of(user, rooms) >= want:
                return time.monotonic() - started
            await asyncio.sleep(0.05)
        self.fail(f"in {self.rooms_of(user, rooms)} of {want} rooms")

    async def test_a_new_admin_of_120_students(self) -> None:
        await self.start()
        owner, o_token = await self.new_user("owner")
        course = self.owned_course(owner, o_token, requires=True)
        people = [await self.new_user(f"student{n}") for n in range(STUDENTS)]

        def enrol(person: Tuple[str, str]) -> str:
            room = self.analytics_room(*person)
            # The join alone shares: no call from the student's app.
            self.enter(course, person[1])
            return room

        with ThreadPoolExecutor(max_workers=8) as pool:
            rooms: List[str] = list(pool.map(enrol, people))
        await self.in_rooms(owner, rooms, STUDENTS)

        late, _ = await self.admin("late", (course, o_token))
        took = await self.in_rooms(late, rooms, STUDENTS)
        print(f"\ncourse share: a new admin was in {STUDENTS} rooms after {took:.1f} s")

        # Synapse killed halfway through the next one finishes it.
        halfway, _ = await self.admin("halfway", (course, o_token))
        await self.in_rooms(halfway, rooms, STUDENTS // 3)
        await self.crash_and_restart()
        done = self.rooms_of(halfway, rooms)
        self.assertLess(done, STUDENTS)
        await self.in_rooms(halfway, rooms, STUDENTS)

        # Lowered, they are out of all of them.
        self.set_level(course, o_token, late, 0)
        started = time.monotonic()
        while self.rooms_of(late, rooms):
            self.assertLess(time.monotonic() - started, 240)
            await asyncio.sleep(0.05)
        took = time.monotonic() - started
        print(f"course share: a lowered admin was out of them after {took:.1f} s")
        self.assertEqual(self.rooms_of(owner, rooms), STUDENTS)

        # The course is deleted, and Synapse killed halfway through that. The
        # teacher who asked is still in the course, and asks again.
        with ThreadPoolExecutor(max_workers=1) as pool:
            asked = pool.submit(self.delete, course, o_token)
            while self.members(course) > STUDENTS // 2:
                await asyncio.sleep(0.01)
            await self.crash_and_restart()
            with self.assertRaises(requests.exceptions.ConnectionError):
                asked.result()
        self.assertGreater(self.members(course), 1)
        self.assertEqual(self.delete(course, o_token).status_code, 200)
        started = time.monotonic()
        for teacher in (owner, halfway):
            while self.rooms_of(teacher, rooms):
                self.assertLess(time.monotonic() - started, 240)
                await asyncio.sleep(0.05)
        took = time.monotonic() - started
        print(f"course share: a deleted course's admins were out after {took:.1f} s")
        for (_, token), room in zip(people, rooms):
            self.assertEqual(self.record(course, room, token), {})

    async def test_a_deleted_course_shares_with_no_one(self) -> None:
        """However a course is deleted, and whoever is taken out of it first,
        nobody keeps a student's room because of it. An admin of another
        course the student shares with never leaves their room."""
        await self.start()
        bot, b_token = await self.new_user("bot", admin=True)

        def by_owner(course: str, o_token: str, _others: List[str]) -> None:
            got = self.delete(course, o_token)
            self.assertEqual(got.status_code, 200, got.text)

        def by_bot(course: str, o_token: str, others: List[str]) -> None:
            self.enter(course, b_token)
            self.set_level(course, o_token, bot, 150)
            by_owner(course, b_token, others)

        def by_leaving(course: str, o_token: str, others: List[str]) -> None:
            # Without the endpoint, and a student the last one out.
            owner = self.ok("GET", "/_matrix/client/v3/account/whoami", o_token)
            for token in others[:2]:
                self.leave(course, token)
            self.ok(
                "POST",
                f"/_synapse/admin/v1/deactivate/{quote(owner['user_id'])}",
                b_token,
                body={"erase": False},
            )
            for token in others[2:]:
                self.leave(course, token)

        # The endpoint takes people out by name, whoever asked last: the
        # students first, then the course's admins first.
        for teacher, delete in (
            ("zteacher", by_owner),
            ("ateacher", by_bot),
            ("bteacher", by_leaving),
        ):
            with self.subTest(delete=delete.__name__):
                await self.deleted_course(teacher, delete)

    async def deleted_course(
        self, teacher: str, delete: Callable[[str, str, List[str]], None]
    ) -> None:
        owner, o_token = await self.new_user(f"{teacher}own")
        course = self.owned_course(owner, o_token, requires=True)
        other = self.owned_course(owner, o_token)
        x_owner, x_token = await self.new_user(f"{teacher}x")
        kept_course = self.owned_course(x_owner, x_token)
        admin, a_token = await self.admin(f"{teacher}admin", (course, o_token))
        both, both_token = await self.admin(
            f"{teacher}both", (course, o_token), (kept_course, x_token)
        )
        helper, h_token = await self.new_user(f"{teacher}helper")
        self.enter(course, h_token)
        teachers = [owner, admin, both]
        # ``other`` is the owner's too, and none of these shares with it.
        students = [
            await self.student(f"student{n}{teacher}", other, course)
            for n in range(CLASS)
        ]
        for _, token, room in students:
            self.all_become(room, token, teachers, "join")
        kept, named, removed, gone = students[:4]
        self.enter(kept_course, kept[1])
        self.allow(kept_course, kept[2], kept[1], x_owner, x_token)
        self.membership_becomes(kept[2], x_owner, kept[1], "join")
        stayed = self.member_event(kept[2], both, kept[1])
        self.allow(course, named[2], named[1], helper, h_token)
        self.membership_becomes(named[2], helper, named[1], "join")
        self.remove(course, o_token, removed[0])
        self.leave(gone[2], gone[1])
        # From before the record: only the owner being there says it was shared.
        old, old_token = await self.new_user(f"studentold{teacher}")
        self.enter(course, old_token)
        old_room = self.analytics_room(old, old_token)
        self.old_share(old_room, old_token, (owner, o_token))

        tokens = [token for user, token, _ in students if user != removed[0]]
        delete(course, o_token, [a_token, both_token, h_token, *tokens, old_token])

        others = [s for s in students if s not in (kept, gone)]
        for student, _, room in [*others, (old, old_token, old_room)]:
            self.becomes(lambda: self.joined(room), [student], "alone in their room")
        self.becomes(lambda: self.joined(gone[2]), [], "a room its student left")
        self.becomes(
            lambda: self.joined(kept[2]),
            sorted([kept[0], both, x_owner]),
            "the other course's admins alone",
        )
        self.assertEqual(self.member_event(kept[2], both, kept[1]), stayed)
        # Waited for: where the course's admins left first, their places in a
        # student's room are gone before the student's own share ends.
        for _, token, room in [kept, *others]:
            self.becomes(lambda: self.record(course, room, token), {}, "an ended share")
        self.assertEqual(self.record(kept_course, kept[2], kept[1]), {"by": "allowed"})
        self.becomes(
            lambda: self.record(course, old_room, old_token) or None,
            None,
            "no share of the older student",
        )

    def joined(self, room: str) -> List[str]:
        """Who is in the room or invited to it, read from the database: its
        student may have left it."""
        conn = psycopg2.connect(self.database_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id FROM local_current_membership WHERE room_id = %s"
                    " AND membership IN ('join', 'invite') ORDER BY user_id",
                    (room,),
                )
                return sorted(user for (user,) in cur.fetchall())
        finally:
            conn.close()
