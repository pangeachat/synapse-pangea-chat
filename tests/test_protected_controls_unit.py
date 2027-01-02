"""The Protected course controls' decisions (pangeachat/.github#799,
managed-accounts "What the course admin controls"): pure functions over a
student's managing courses. The hooks against a real homeserver are in
``test_protected_courses_e2e.py``."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

from synapse.api.errors import Codes

from synapse_pangea_chat.announcements_entry import announcements_entry
from synapse_pangea_chat.student_invitations.controls import (
    CALLS,
    DMS,
    MEDIA,
    OTHER_COURSES,
    Controls,
    Managing,
    call_in_room,
    effective,
    in_room,
    is_call,
    outside,
    with_person,
)
from synapse_pangea_chat.student_invitations.protected import (
    COURSE_MANAGEMENT,
    management,
)

A, B, OTHER = "!a:hs", "!b:hs", "!other:hs"
CHAT = "!chat:hs"


def course(room_id: str, admin: bool = False, **groups: Dict[str, bool]) -> Managing:
    content: Dict[str, Any] = {"protected": True, **groups}
    return Managing(room_id, management(content), admin)


class InRoomTest(unittest.TestCase):
    def test_another_course_needs_the_outside_control(self) -> None:
        self.assertEqual(in_room([course(A)], OTHER, (OTHER,)), "outside.other_courses")
        self.assertEqual(in_room([course(A)], CHAT, (OTHER,)), "outside.other_courses")
        on = course(A, outside={OTHER_COURSES: True})
        self.assertIsNone(in_room([on], CHAT, (OTHER,)))

    def test_the_course_space_itself_is_always_allowed(self) -> None:
        closed = course(A, in_course={OTHER_COURSES: False})
        self.assertIsNone(in_room([closed], A, (A,)))

    def test_the_course_chats_need_the_in_course_control(self) -> None:
        self.assertIsNone(in_room([course(A)], CHAT, (A,)))
        closed = course(A, in_course={OTHER_COURSES: False})
        self.assertEqual(in_room([closed], CHAT, (A,)), "in_course.other_courses")

    def test_a_room_no_course_owns_is_not_governed(self) -> None:
        self.assertIsNone(in_room([course(A)], CHAT, ()))

    def test_the_stricter_course_wins(self) -> None:
        on = course(A, outside={OTHER_COURSES: True})
        self.assertEqual(
            in_room([on, course(B)], CHAT, (OTHER,)), "outside.other_courses"
        )

    def test_a_sibling_managing_course_is_never_another_course(self) -> None:
        # Managed by A and B: a room only B owns is B's own, so A's outside
        # control never takes the student out of it; B's own in-course
        # control still applies to B's chats.
        self.assertIsNone(in_room([course(A), course(B)], CHAT, (B,)))
        self.assertIsNone(in_room([course(A), course(B)], B, (B,)))
        b_closed = course(B, in_course={OTHER_COURSES: False})
        self.assertEqual(
            in_room([course(A), b_closed], CHAT, (B,)), "in_course.other_courses"
        )

    def test_a_room_shared_with_an_outside_course_is_still_another_course(self):
        # Owned by managing course A and an outside course: B's outside
        # control still applies (a shared room is not wholly the student's).
        self.assertEqual(
            in_room([course(A), course(B)], CHAT, (A, OTHER)),
            "outside.other_courses",
        )
        b_on = course(B, outside={OTHER_COURSES: True})
        self.assertIsNone(in_room([course(A), b_on], CHAT, (A, OTHER)))

    def test_an_asking_course_is_another_course_until_accepted(self) -> None:
        # A course only asking the student is another course to managing
        # course A, alone or sharing a room with any other course.
        self.assertEqual(in_room([course(A)], CHAT, (B,)), "outside.other_courses")
        self.assertEqual(in_room([course(A)], B, (B,)), "outside.other_courses")
        self.assertEqual(
            in_room([course(A)], CHAT, (B, OTHER)), "outside.other_courses"
        )

    def test_controls_skip_a_course_the_student_is_admin_of(self) -> None:
        self.assertIsNone(in_room([course(A, admin=True)], CHAT, (OTHER,)))
        closed = course(A, admin=True, in_course={OTHER_COURSES: False})
        self.assertIsNone(in_room([closed], CHAT, (A,)))


class WithPersonTest(unittest.TestCase):
    def test_someone_outside_needs_the_outside_control(self) -> None:
        self.assertEqual(with_person([course(A)], DMS, set()), "outside.dms")
        self.assertEqual(with_person([course(A)], CALLS, set()), "outside.calls")
        on = course(A, outside={DMS: True})
        self.assertIsNone(with_person([on], DMS, set()))

    def test_a_classmate_needs_the_in_course_control(self) -> None:
        self.assertIsNone(with_person([course(A)], DMS, {A}))
        closed = course(A, in_course={DMS: False})
        self.assertEqual(with_person([closed], DMS, {A}), "in_course.dms")

    def test_the_stricter_course_wins(self) -> None:
        # A classmate in A, an outsider to B.
        self.assertEqual(with_person([course(A), course(B)], DMS, {A}), "outside.dms")

    def test_an_admin_course_is_skipped(self) -> None:
        self.assertIsNone(with_person([course(A, admin=True)], DMS, set()))


class CallsTest(unittest.TestCase):
    def test_calls_in_the_course_rooms_and_elsewhere(self) -> None:
        self.assertIsNone(call_in_room([course(A)], (A,)))
        closed = course(A, in_course={CALLS: False})
        self.assertEqual(call_in_room([closed], (A,)), "in_course.calls")
        self.assertEqual(call_in_room([course(A)], (OTHER,)), "outside.calls")
        self.assertEqual(call_in_room([course(A)], ()), "outside.calls")

    def test_call_event_types(self) -> None:
        for kind in (
            "m.call.invite",
            "org.matrix.call.sdp_stream_metadata_changed",
            "com.famedly.call.member",
            "org.matrix.msc3401.call.member",
            "org.matrix.msc3401.call",
            # MatrixRTC: the ring the app sends, its decline, and their
            # stable and earlier names.
            "org.matrix.msc4075.rtc.notification",
            "org.matrix.msc4075.call.notify",
            "m.rtc.notification",
            "m.call.notify",
            "org.matrix.msc4310.rtc.decline",
            "m.rtc.decline",
            "org.matrix.msc4143.rtc.member",
            "m.rtc.member",
            "io.element.call.encryption_keys",
        ):
            self.assertTrue(is_call(kind), kind)
        # ``pangea.call`` is the record of a call that ended, not a call.
        for kind in (
            "m.room.message",
            "m.reaction",
            "m.callout",
            "pangea.call",
            "m.rtcx",
            "org.matrix.msc4143.rtc_foci",
        ):
            self.assertFalse(is_call(kind), kind)


class OutsideAndEffectiveTest(unittest.TestCase):
    def test_browsing_and_creating_a_course(self) -> None:
        self.assertEqual(outside([course(A)], OTHER_COURSES), "outside.other_courses")
        on = course(A, outside={OTHER_COURSES: True})
        self.assertIsNone(outside([on], OTHER_COURSES))
        self.assertIsNone(outside([], OTHER_COURSES))

    def test_effective_controls_are_the_stricter_of_each(self) -> None:
        a = course(A, outside={DMS: True, CALLS: True})
        b = course(B, outside={DMS: True}, in_course={CALLS: False})
        self.assertEqual(
            effective([a, b, course(OTHER, admin=True)]),
            {
                "outside": {
                    OTHER_COURSES: False,
                    DMS: True,
                    CALLS: False,
                    MEDIA: True,
                },
                "in_course": {
                    OTHER_COURSES: True,
                    DMS: True,
                    CALLS: False,
                    MEDIA: True,
                },
            },
        )

    def test_nothing_is_restricted_without_a_managing_course(self) -> None:
        self.assertTrue(all(all(g.values()) for g in effective([]).values()))


if __name__ == "__main__":
    unittest.main()


class _State:
    def __init__(self, content: Dict[str, Any]) -> None:
        self.content = content


class _Main:
    def __init__(self) -> None:
        self.joined: List[str] = []

    async def get_users_in_room(self, room_id: str) -> List[str]:
        return self.joined


class _Api:
    """``get_room_state`` over a map of course to its management content."""

    def __init__(self, contents: Dict[str, Dict[str, Any]]) -> None:
        self._contents = contents
        self.main = _Main()
        self.state_reads = 0
        self.server_name = "hs"
        self._hs = SimpleNamespace(
            get_datastores=lambda: SimpleNamespace(main=self.main),
            get_storage_controllers=lambda: SimpleNamespace(
                state=SimpleNamespace(get_current_state_event=self.current_state)
            ),
            get_clock=lambda: SimpleNamespace(time=lambda: 0.0),
        )

    async def current_state(self, room_id: str, kind: str, key: str) -> Any:
        """Synapse's cached current state: no room here has a create event."""
        return None

    async def get_room_state(self, room_id: str, keys: Any) -> Dict[Any, Any]:
        self.state_reads += 1
        content = self._contents.get(room_id)
        return {} if content is None else {(COURSE_MANAGEMENT, ""): _State(content)}


class _Store:
    # Every (user, course) with a managed record: only A and B are Protected.
    ROWS: Dict[str, List[str]] = {"@s:hs": [A, B, OTHER], "@seat:hs": [OTHER]}

    def __init__(self) -> None:
        self.calls: List[str] = []
        self.broken = False

    def watch_managed(self, watcher: Any) -> None:
        pass

    async def managing_courses(self, user_ids: Any) -> Dict[str, List[str]]:
        self.calls.append("managing_courses")
        if self.broken:
            raise RuntimeError("down")
        return {u: self.ROWS[u] for u in user_ids if u in self.ROWS}


class _Admins:
    async def is_course_admin(self, room_id: str, user_id: str) -> bool:
        return room_id == B


class ManagingTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_protected_courses_manage(self) -> None:
        # Every seat claim writes a record, in any course: only a Protected
        # course's record makes its controls apply.
        api = _Api({A: {"protected": True}, B: {"protected": True}, OTHER: {}})
        with patch(CHAT_COURSES):
            controls = Controls(api, _Store(), _Admins(), ())
        managing = await controls.managing(["@s:hs"])
        self.assertEqual(
            [(c.room_id, c.is_admin) for c in managing["@s:hs"]],
            [(A, False), (B, True)],
        )


CHAT_COURSES = "synapse_pangea_chat.student_invitations.controls.ChatCourses"
REPORT = "synapse_pangea_chat.student_invitations.controls.report_failure"
U, V, W = "@u:hs", "@v:hs", "@w:hs"


UNAVAILABLE_ANSWER = (
    Codes.FORBIDDEN,
    {"org.pangea.control": "unavailable", "org.pangea.control_by": "you"},
)


class UnmanagedCostTest(unittest.IsolatedAsyncioTestCase):
    """An unmanaged user costs no read of the module's and is never failed by
    it; a managed one is refused when their controls cannot be read."""

    async def asyncSetUp(self) -> None:
        self.api = _Api({A: {"protected": True}, B: {"protected": True}})
        self.store = _Store()
        with patch(CHAT_COURSES):
            self.controls = Controls(self.api, self.store, _Admins(), ())

    async def actions(self, user: str, other: str) -> List[Any]:
        send = SimpleNamespace(
            sender=user, room_id="!r:hs", type="m.room.message", redacts=None
        )
        return [
            await self.controls.check_event_for_spam(send),
            await self.controls.user_may_join_room(user, "!r:hs", False),
            await self.controls.user_may_invite(user, other, "!r:hs"),
            await self.controls.user_may_create_room(user, {"invite": [other]}),
            await self.controls.user_may_send_3pid_invite(user, "email", "x", "!r:hs"),
        ]

    async def test_unmanaged_actions_read_nothing_once_loaded(self) -> None:
        for user, managed in (("@s:hs", True), ("@seat:hs", False), (U, False)):
            self.assertEqual(await self.controls.is_managed(user), managed)
        self.store.calls.clear()
        self.api.state_reads = 0
        # A seat claimant of a non-Protected course is not managed; a group
        # room with a managed member is judged on its sender alone.
        self.api.main.joined = [U, V, "@s:hs"]
        self.assertEqual(await self.actions("@seat:hs", U), ["NOT_SPAM"] * 5)
        self.assertEqual((self.store.calls, self.api.state_reads), ([], 0))

    async def test_unmanaged_actions_are_allowed_when_the_store_fails(self) -> None:
        self.store.broken = True
        with patch(REPORT) as report:
            self.assertEqual(await self.actions(U, V), ["NOT_SPAM"] * 5)
        self.assertTrue(report.called)
        with patch(REPORT):
            status = await self.controls.status(U)
        self.assertEqual(status["courses"], [])

    async def test_a_failed_read_is_not_kept(self) -> None:
        # With no timer to correct it, a kept failure would leave a managed
        # student unenforced until their next write. While the read fails, a
        # party not yet known to be managed is allowed (reported), and every
        # request reads again rather than reusing the failure.
        self.store.broken = True
        with patch(REPORT) as report:
            self.assertEqual(await self.actions("@s:hs", U), ["NOT_SPAM"] * 5)
            self.assertEqual(report.call_count, 5)
        self.assertGreaterEqual(self.store.calls.count("managing_courses"), 5)
        self.store.calls.clear()
        with patch(REPORT):
            await self.controls.status("@s:hs")
        self.assertEqual(self.store.calls, ["managing_courses"])
        # The store back: the very next request knows the student and
        # enforces; their controls failing to read now refuses.
        self.store.broken = False
        self.assertTrue(await self.controls.is_managed("@s:hs"))
        self.store.broken = True
        with patch(REPORT):
            self.assertEqual(await self.actions("@s:hs", U), [UNAVAILABLE_ANSWER] * 5)

    async def test_a_managed_party_is_refused_when_the_store_fails(self) -> None:
        self.assertTrue(await self.controls.is_managed("@s:hs"))
        self.store.broken = True
        with patch(REPORT):
            answers = await self.actions("@s:hs", U)
        self.assertEqual(answers, [UNAVAILABLE_ANSWER] * 5)
        # Both ways: someone unmanaged inviting the managed student.
        with patch(REPORT):
            self.assertEqual(
                await self.controls.user_may_invite(U, "@s:hs", "!r:hs"),
                UNAVAILABLE_ANSWER,
            )

    async def test_the_modules_own_writes_drop_the_users_they_change(self) -> None:
        # The store's write calls the watcher in its transaction (the real
        # store's every write path: test_protected_managed_cache_unit).
        self.assertFalse(await self.controls.is_managed(W))
        self.store.ROWS = {**_Store.ROWS, W: [A]}
        self.assertFalse(await self.controls.is_managed(W))
        streamed: List[Any] = []
        self.api.main._send_invalidation_to_replication = (
            lambda txn, name, keys: streamed.append((name, keys))
        )
        txn = SimpleNamespace(call_after=lambda f, *a: f(*a))
        self.controls._managed_changed(txn, [W, W])
        self.assertEqual(
            streamed,
            [("synapse_pangea_chat.student_invitations.controls.managed_lookup", (W,))],
        )
        self.assertTrue(await self.controls.is_managed(W))

    async def test_protected_courses_for_the_safety_page(self) -> None:
        # Only the Protected courses managing the sender, the one they are
        # admin of included, read from the records even before this
        # process's set knows the student.
        self.assertEqual(await self.controls.protected_courses("@s:hs"), (A, B))
        self.assertEqual(self.store.calls, ["managing_courses"])
        self.assertEqual(await self.controls.protected_courses("@seat:hs"), ())
        self.store.broken = True
        with self.assertRaises(RuntimeError):
            await self.controls.protected_courses("@s:hs")


# --- a managed student's own analytics room (synapse-pangea-chat#438) ---

S, TA, TO, X = "@student:hs", "@admin:hs", "@teacher:hs", "@stranger:hs"
MINE, THEIRS, ROOM = "!analytics:hs", "!theirs:hs", "!room:hs"
CONTROLS_MODULE = "synapse_pangea_chat.student_invitations.controls"


class _Event:
    def __init__(self, sender: str, content: Dict[str, Any]) -> None:
        self.sender = sender
        self.content = content


class _RoomsApi(_Api):
    """Create events, members and course management over plain maps."""

    def __init__(self) -> None:
        super().__init__({A: {"protected": True}})
        self.creators: Dict[str, Any] = {
            MINE: (S, "p.analytics"),
            THEIRS: (X, "p.analytics"),
            ROOM: (S, None),
        }
        self.members: Dict[str, List[str]] = {}
        self.rooms: Dict[str, List[str]] = {S: [A, OTHER], TA: [A], TO: [OTHER]}
        # Spaces with a course plan; any other space is a community.
        self.courses = {A, B, OTHER}
        main = self.main
        main.get_rooms_for_user = self._rooms_for
        main.get_local_current_membership_for_user_in_room = self._membership

    async def _rooms_for(self, user_id: str) -> List[str]:
        return self.rooms.get(user_id, [])

    async def _membership(self, user_id: str, room_id: str) -> Any:
        return ("join" if room_id in self.rooms.get(user_id, []) else None), None

    async def current_state(self, room_id: str, kind: str, key: str) -> Any:
        creator = self.creators.get(room_id)
        if kind != "m.room.create" or creator is None:
            return None
        return _Event(creator[0], {"type": creator[1]} if creator[1] else {})

    async def get_room_state(self, room_id: str, keys: Any) -> Dict[Any, Any]:
        kind = keys[0][0]
        if kind == "pangea.course_plan":
            plan = {"uuid": "plan"} if room_id in self.courses else {}
            return {(kind, ""): _State(plan)}
        if kind == "m.room.member":
            return {
                ("m.room.member", u): _Event(u, {"membership": "join"})
                for u in self.members.get(room_id, [])
            }
        return await super().get_room_state(room_id, keys)


class _RoomsAdmins:
    ADMINS = {A: {TA}, OTHER: {TO}}

    async def is_course_admin(self, room_id: str, user_id: str) -> bool:
        return user_id in self.ADMINS.get(room_id, set())


class _Owners:
    def __init__(self) -> None:
        self.owners: Dict[str, Any] = {}

    def position_now(self) -> int:
        return 0

    async def for_room(self, room_id: str, position: int) -> Any:
        return self.owners.get(room_id, ())


def _send(sender: str, room_id: str, kind: str = "pangea.construct", **extra: Any):
    return SimpleNamespace(
        sender=sender,
        room_id=room_id,
        type=kind,
        redacts=None,
        state_key=extra.get("state_key"),
        content=extra.get("content", {}),
    )


def _refusal(control: str, by: str = "you") -> Any:
    return (
        Codes.FORBIDDEN,
        {"org.pangea.control": control, "org.pangea.control_by": by},
    )


class AnalyticsRoomTest(unittest.IsolatedAsyncioTestCase):
    """The student is managed by Protected A and was already in OTHER, an
    ordinary course; the app linked their analytics room into OTHER."""

    async def asyncSetUp(self) -> None:
        self.api = _RoomsApi()
        store = _Store()
        store.ROWS = {S: [A]}
        self.owners = _Owners()
        self.owners.owners = {MINE: (OTHER,), THEIRS: (OTHER,), ROOM: (OTHER,)}
        with patch(CHAT_COURSES) as courses:
            courses.from_homeserver.return_value = self.owners
            self.controls = Controls(self.api, store, _RoomsAdmins(), ())

    async def test_the_students_own_uploads_are_allowed(self) -> None:
        self.api.main.joined = [S, TA, TO]
        answer = await self.controls.check_event_for_spam(_send(S, MINE))
        self.assertEqual(answer, "NOT_SPAM")

    async def test_the_managing_admin_is_invited_and_joins(self) -> None:
        self.api.main.joined = [S]
        self.api.members[MINE] = [S]
        c = self.controls
        self.assertEqual(await c.user_may_invite(S, TA, MINE), "NOT_SPAM")
        self.api.members[MINE] = [S, TA]
        self.assertEqual(await c.user_may_join_room(TA, MINE, True), "NOT_SPAM")
        join = _send(
            TA,
            MINE,
            "m.room.member",
            state_key=TA,
            content={"membership": "join"},
        )
        self.assertEqual(await c.check_event_for_spam(join), "NOT_SPAM")

    async def test_another_courses_teacher_follows_the_switch(self) -> None:
        self.api.main.joined = [S]
        self.assertEqual(await self.controls.user_may_invite(S, TO, MINE), "NOT_SPAM")
        with patch(f"{CONTROLS_MODULE}.OTHER_COURSE_TEACHERS_SEE_ANALYTICS", False):
            self.assertEqual(
                await self.controls.user_may_invite(S, TO, MINE),
                _refusal("outside.other_courses"),
            )

    async def test_anyone_else_is_refused(self) -> None:
        self.api.main.joined = [S, X]
        self.api.members[MINE] = [S, X]
        c = self.controls
        self.assertEqual(await c.user_may_invite(S, X, MINE), _refusal("outside.dms"))
        self.assertEqual(
            await c.user_may_join_room(X, MINE, True), _refusal("outside.dms")
        )
        self.assertEqual(
            await c.check_event_for_spam(_send(X, MINE, "m.room.message")),
            _refusal("outside.dms"),
        )
        self.assertEqual(
            await c.user_may_send_3pid_invite(S, "email", "x", MINE),
            _refusal("outside.dms"),
        )
        self.assertEqual(
            await c.user_may_create_room(
                S, {"invite": [X], "creation_content": {"type": "p.analytics"}}
            ),
            _refusal("outside.dms"),
        )
        # Leaving is never refused.
        leave = _send(
            X, MINE, "m.room.member", state_key=X, content={"membership": "leave"}
        )
        self.assertEqual(await c.check_event_for_spam(leave), "NOT_SPAM")

    async def test_a_new_unlinked_room_is_not_read_as_a_direct_message(self) -> None:
        # Student and one teacher: the shape of a direct message, before the
        # room's link to any course lands.
        self.owners.owners[MINE] = ()
        self.api.main.joined = [S, TO]
        self.api.members[MINE] = [S, TO]
        c = self.controls
        self.assertEqual(await c.user_may_invite(S, TO, MINE), "NOT_SPAM")
        self.assertEqual(await c.user_may_join_room(TO, MINE, True), "NOT_SPAM")
        self.assertEqual(await c.check_event_for_spam(_send(S, MINE)), "NOT_SPAM")
        self.assertEqual(
            await c.user_may_create_room(
                S, {"invite": [TA], "creation_content": {"type": "p.analytics"}}
            ),
            "NOT_SPAM",
        )

    async def test_other_rooms_keep_the_usual_rules(self) -> None:
        # Someone else's analytics room and an ordinary room, both linked to
        # OTHER, are another course's rooms to the student.
        self.api.main.joined = [S, X, TO]
        for room in (THEIRS, ROOM):
            self.assertEqual(
                await self.controls.check_event_for_spam(_send(S, room)),
                _refusal("outside.other_courses"),
                room,
            )
            self.assertEqual(
                await self.controls.user_may_join_room(S, room, True),
                _refusal("outside.other_courses"),
                room,
            )

    async def test_a_member_cannot_let_anyone_else_in(self) -> None:
        # More than two members: the outsider is no party to a direct message,
        # and the teacher inviting them is not managed.
        self.api.main.joined = [S, TA, TO]
        self.api.members[MINE] = [S, TA, TO]
        c = self.controls
        self.assertEqual(await c.user_may_invite(TO, X, MINE), _refusal("outside.dms"))
        self.assertEqual(
            await c.user_may_join_room(X, MINE, True), _refusal("outside.dms")
        )
        self.assertEqual(await c.user_may_invite(TO, TA, MINE), "NOT_SPAM")

    async def test_no_one_chats_or_calls_there(self) -> None:
        self.api.main.joined = [S, TO]
        c = self.controls
        for sender in (S, TO, TA):
            self.assertEqual(
                await c.check_event_for_spam(_send(sender, MINE, "m.room.message")),
                _refusal("outside.dms"),
                sender,
            )
            self.assertEqual(
                await c.check_event_for_spam(_send(sender, MINE, "m.rtc.notification")),
                _refusal("outside.calls"),
                sender,
            )
        state = _send(S, MINE, "m.room.join_rules", state_key="")
        self.assertEqual(await c.check_event_for_spam(state), "NOT_SPAM")

    async def test_a_large_room_is_still_no_chat_and_no_email_way_in(self) -> None:
        # More than two members: unmanaged senders are judged by the rule too.
        self.api.main.joined = [S, TA, TO]
        c = self.controls
        for sender in (TA, TO):
            self.assertEqual(
                await c.check_event_for_spam(_send(sender, MINE, "m.room.message")),
                _refusal("outside.dms"),
                sender,
            )
            self.assertEqual(
                await c.check_event_for_spam(_send(sender, MINE, "m.call.invite")),
                _refusal("outside.calls"),
                sender,
            )
        self.assertEqual(
            await c.user_may_send_3pid_invite(TO, "email", "x", MINE),
            _refusal("outside.dms"),
        )

    async def test_a_community_admin_is_not_a_teacher(self) -> None:
        # TO admins a space the student shares that has no course plan.
        self.api.courses.discard(OTHER)
        c = self.controls
        self.assertEqual(await c.user_may_invite(S, TO, MINE), _refusal("outside.dms"))
        self.assertEqual(
            await c.user_may_join_room(TO, MINE, True), _refusal("outside.dms")
        )

    async def test_a_member_let_in_earlier_writes_nothing_in_a_large_room(self) -> None:
        # An outsider already joined (before management, or through a large
        # room) is refused every event type, not only chat; a teacher is not.
        self.api.main.joined = [S, TA, X]
        c = self.controls
        for event_type in ("pangea.construct", "m.room.encrypted"):
            self.assertEqual(
                await c.check_event_for_spam(_send(X, MINE, event_type)),
                _refusal("outside.dms"),
                event_type,
            )
            self.assertEqual(
                await c.check_event_for_spam(_send(TA, MINE, event_type)),
                "NOT_SPAM",
                event_type,
            )


# --- sending images and videos (pangeachat/admin-dash#524) ---


class MediaTest(unittest.IsolatedAsyncioTestCase):
    """Student S is managed by Protected A, which owns ROOM; OTHER is a course
    that does not manage them. ``in_course.media`` covers A's chats, and
    ``outside.media`` every other chat, as the dms and calls controls do."""

    async def asyncSetUp(self) -> None:
        self.api = _RoomsApi()
        self.store = _Store()
        self.store.ROWS = {S: [A]}
        self.owners = _Owners()
        self.owners.owners = {ROOM: (A,), THEIRS: (OTHER,)}
        self.reachable = "@bot:hs"
        with patch(CHAT_COURSES) as courses:
            courses.from_homeserver.return_value = self.owners
            self.controls = Controls(
                self.api, self.store, _RoomsAdmins(), (self.reachable,)
            )
        self.api.creators[ROOM] = (TA, None)
        self.api.creators[THEIRS] = (TO, None)
        self.api.main.joined = [S, TA, TO, X]

    def set(self, **groups: Dict[str, bool]) -> None:
        self.api._contents[A] = {"protected": True, **groups}

    async def send(
        self, sender: str, room: str, content: Dict[str, Any], kind: str
    ) -> Any:
        return await self.controls.check_event_for_spam(
            _send(sender, room, kind, content=content)
        )

    async def image(self, sender: str, room: str) -> Any:
        return await self.send(sender, room, {"msgtype": "m.image"}, "m.room.message")

    def dm(self, other: str) -> str:
        room = f"!dm-{other}:hs"
        self.api.creators[room] = (S, None)
        self.api.members[room] = [S, other]
        self.api.main.joined = [S, other]
        return room

    MEDIA: List[Tuple[str, Dict[str, Any]]] = [
        ("m.room.message", {"msgtype": "m.image", "body": "a.png"}),
        ("m.room.message", {"msgtype": "m.video", "body": "a.mp4"}),
        (
            "m.room.message",
            {"msgtype": "m.file", "info": {"mimetype": "image/png"}},
        ),
        (
            "m.room.message",
            {"msgtype": "m.file", "info": {"mimetype": "video/mp4"}},
        ),
        (
            "m.room.message",
            {"msgtype": "m.text", "m.new_content": {"msgtype": "m.image"}},
        ),
        ("m.sticker", {"body": "sticker", "url": "mxc://hs/x"}),
    ]
    NOT_MEDIA: List[Tuple[str, Dict[str, Any]]] = [
        ("m.room.message", {"msgtype": "m.text", "body": "hi"}),
        ("m.room.message", {"msgtype": "m.audio", "body": "a.ogg"}),
        (
            "m.room.message",
            {"msgtype": "m.file", "info": {"mimetype": "application/pdf"}},
        ),
        ("m.room.message", {"msgtype": "m.file"}),
    ]

    async def test_an_existing_course_without_the_keys_allows_media(self) -> None:
        self.set(outside={DMS: True, OTHER_COURSES: True})
        for room in (ROOM, THEIRS, self.dm(X)):
            for kind, content in self.MEDIA:
                self.assertEqual(
                    await self.send(S, room, content, kind), "NOT_SPAM", (room, content)
                )

    async def test_in_course_media_off_refuses_in_the_courses_chats(self) -> None:
        self.set(in_course={MEDIA: False})
        for kind, content in self.MEDIA:
            self.assertEqual(
                await self.send(S, ROOM, content, kind),
                _refusal("in_course.media"),
                content,
            )
        for kind, content in self.NOT_MEDIA:
            self.assertEqual(
                await self.send(S, ROOM, content, kind), "NOT_SPAM", content
            )
        # Outside the course it is the outside switch's to decide: on.
        self.set(in_course={MEDIA: False}, outside={DMS: True, OTHER_COURSES: True})
        self.assertEqual(await self.image(S, self.dm(X)), "NOT_SPAM")
        self.api.main.joined = [S, TA, TO, X]
        self.assertEqual(await self.image(S, THEIRS), "NOT_SPAM")

    async def test_outside_media_off_refuses_everywhere_else(self) -> None:
        self.set(outside={MEDIA: False, DMS: True, OTHER_COURSES: True})
        self.assertEqual(await self.image(S, ROOM), "NOT_SPAM")
        self.assertEqual(await self.image(S, THEIRS), _refusal("outside.media"))
        self.assertEqual(await self.image(S, self.dm(X)), _refusal("outside.media"))
        # A group no course owns is outside too.
        group = "!group:hs"
        self.api.creators[group] = (S, None)
        self.api.main.joined = [S, X, TO]
        self.assertEqual(await self.image(S, group), _refusal("outside.media"))

    async def test_a_direct_message_with_a_classmate_is_in_the_course(self) -> None:
        # Joined to A: the in-course switch decides, as for messages.
        self.api.rooms[X] = [A]
        self.set(outside={MEDIA: False}, in_course={MEDIA: True})
        self.assertEqual(await self.image(S, self.dm(X)), "NOT_SPAM")
        self.set(outside={MEDIA: True, DMS: True}, in_course={MEDIA: False})
        self.assertEqual(await self.image(S, self.dm(X)), _refusal("in_course.media"))

    async def test_media_off_never_restricts_anyone_else(self) -> None:
        self.set(in_course={MEDIA: False}, outside={MEDIA: False})
        self.assertEqual(await self.image(TA, ROOM), "NOT_SPAM")
        self.assertEqual(await self.image(X, ROOM), "NOT_SPAM")

    async def test_the_bot_support_and_the_admin_are_exempt(self) -> None:
        self.set(in_course={MEDIA: False}, outside={MEDIA: False, DMS: True})
        for other in (self.reachable, TA):
            self.assertEqual(await self.image(S, self.dm(other)), "NOT_SPAM", other)
        self.assertEqual(await self.image(S, self.dm(X)), _refusal("outside.media"))

    async def test_a_group_of_only_exempt_accounts_is_exempt(self) -> None:
        """A support chat the team was brought into."""
        self.set(in_course={MEDIA: False}, outside={MEDIA: False, DMS: True})
        room = self.dm(self.reachable)
        for members, expected in (
            ([S, self.reachable, TA], "NOT_SPAM"),
            ([S, self.reachable, X], _refusal("outside.media")),
        ):
            self.api.members[room] = self.api.main.joined = members
            self.assertEqual(await self.image(S, room), expected, members)

    async def test_the_strictest_managing_course_wins(self) -> None:
        self.store.ROWS = {S: [A, OTHER]}
        self.api._contents[OTHER] = {"protected": True}
        self.owners.owners[ROOM] = (A,)
        self.set(in_course={MEDIA: False})
        self.assertEqual(await self.image(S, ROOM), _refusal("in_course.media"))
        managing = (await self.controls.managing([S]))[S]
        self.assertEqual(effective(managing)["in_course"][MEDIA], False)
        self.assertEqual(effective(managing)["outside"][MEDIA], True)


# --- the default-chat sync's Announcements join (synapse-pangea-chat#463) ---

ANN, INTRO = "!announcements:hs", "!introductions:hs"
CLOSED = {"protected": True, "in_course": {OTHER_COURSES: False}}


class AnnouncementsExemptionTest(unittest.TestCase):
    def test_the_in_course_control_is_lifted_for_the_courses_own_room(self) -> None:
        closed = course(A, in_course={OTHER_COURSES: False})
        self.assertIsNone(in_room([closed], CHAT, (A,), exempt_inside=True))

    def test_an_outside_control_still_applies(self) -> None:
        # Managed by A too, whose "other courses" is off: B's Announcements
        # is another course to A, and stays refused.
        b_closed = course(B, in_course={OTHER_COURSES: False})
        self.assertEqual(
            in_room([course(A), b_closed], CHAT, (B, OTHER), exempt_inside=True),
            "outside.other_courses",
        )


class AnnouncementsJoinTest(unittest.IsolatedAsyncioTestCase):
    """The student is managed by Protected A, whose "Course chats and
    sessions" is off. The default-chat sync joins them to A's Announcements
    under ``announcements_entry``; nothing else gets past the switch."""

    async def asyncSetUp(self) -> None:
        self.api = _RoomsApi()
        self.api._contents[A] = CLOSED
        self.aliases = {
            ANN: ["#announcementsChat_a_1:hs"],
            INTRO: ["#introductionChat_a_1:hs"],
        }

        async def aliases(room_id: str) -> List[str]:
            return self.aliases.get(room_id, [])

        self.api.main.get_aliases_for_room = aliases
        store = _Store()
        store.ROWS = {S: [A]}
        owners = _Owners()
        owners.owners = {ANN: (A,), INTRO: (A,)}
        with patch(CHAT_COURSES) as courses:
            courses.from_homeserver.return_value = owners
            self.controls = Controls(self.api, store, _RoomsAdmins(), ())

    async def test_a_students_own_join_stays_refused(self) -> None:
        refused = _refusal("in_course.other_courses")
        self.assertEqual(await self.controls.user_may_join_room(S, ANN, False), refused)

    async def test_the_syncs_join_to_announcements_is_allowed(self) -> None:
        with announcements_entry(S, ANN):
            self.assertEqual(
                await self.controls.user_may_join_room(S, ANN, False), "NOT_SPAM"
            )
            # The invite the sync falls back to in a chat made before the
            # restricted join rule, too.
            self.assertEqual(
                await self.controls.user_may_invite(TA, S, ANN), "NOT_SPAM"
            )

    async def test_only_announcements(self) -> None:
        refused = _refusal("in_course.other_courses")
        with announcements_entry(S, INTRO):
            self.assertEqual(
                await self.controls.user_may_join_room(S, INTRO, False), refused
            )

    async def test_only_the_user_and_room_named(self) -> None:
        refused = _refusal("in_course.other_courses")
        with announcements_entry("@someone:hs", ANN):
            self.assertEqual(
                await self.controls.user_may_join_room(S, ANN, False), refused
            )
        self.aliases["!other_ann:hs"] = ["#announcementsChat_a_2:hs"]
        with announcements_entry(S, "!other_ann:hs"):
            self.assertEqual(
                await self.controls.user_may_join_room(S, ANN, False), refused
            )

    async def test_sending_in_announcements_stays_refused(self) -> None:
        with announcements_entry(S, ANN):
            self.assertEqual(
                await self.controls.check_event_for_spam(
                    _send(S, ANN, "m.room.message")
                ),
                _refusal("in_course.other_courses"),
            )

    async def test_a_managed_inviter_is_not_spared(self) -> None:
        # Only the user being put into Announcements is spared; a managed
        # student inviting them is still in the course's chats.
        self.controls._store.ROWS = {S: [A], X: [A]}
        with announcements_entry(S, ANN):
            answer = await self.controls.user_may_invite(X, S, ANN)
        assert isinstance(answer, tuple), answer
        self.assertEqual(answer[1]["org.pangea.control"], "in_course.other_courses")
