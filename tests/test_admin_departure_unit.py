"""A course admin who stops being one leaves the students' analytics rooms a
course's share put them in (synapse-pangea-chat#482): which events start it,
which rooms they leave, and when they stay. Against a real homeserver, in
``test_protected_courses_e2e.py``."""

from __future__ import annotations

import asyncio
import contextlib
import unittest
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List, Optional, Set, Tuple
from unittest.mock import MagicMock, patch

from synapse_pangea_chat.grant_instructor_analytics_access.grant_instructor_analytics_access import (
    ALLOWED_BY_STUDENT,
    REQUIRED_BY_COURSE,
    SHARED_WHILE_MANAGED_BY,
)
from synapse_pangea_chat.student_invitations import report
from synapse_pangea_chat.student_invitations.admin_departure import (
    AdminDeparture,
    no_longer_admin,
)

COURSE = "!course:hs"  # the course the admin departs
OTHER = "!other:hs"  # another course
ADMIN = "@admin:hs"
STUDENT = "@student:hs"
MATE = "@mate:hs"
ANALYTICS = "!analytics:hs"  # STUDENT's
MATE_ANALYTICS = "!mate-analytics:hs"
OWN_ANALYTICS = "!own-analytics:hs"  # ADMIN's own
CHAT = "!chat:hs"
SET_MEMBERSHIP = (
    "synapse_pangea_chat.student_invitations.admin_departure.set_membership"
)
VERSION = SimpleNamespace(
    msc4289_creator_power_enabled=False, implicit_room_creator=True
)


def ev(
    type: str,
    content: Dict[str, Any],
    *,
    room: str = COURSE,
    state_key: Optional[str] = "",
    sender: str = ADMIN,
    event_id: str = "$e",
    replaces: Optional[str] = None,
) -> Any:
    return SimpleNamespace(
        type=type,
        content=content,
        room_id=room,
        state_key=state_key,
        get_state_key=lambda: state_key,
        sender=sender,
        event_id=event_id,
        unsigned={"replaces_state": replaces} if replaces else {},
        room_version=VERSION,
    )


def create(kind: Optional[str], sender: str, room: str) -> Any:
    content = {"type": kind} if kind else {}
    return ev("m.room.create", content, room=room, sender=sender)


class AsyncioLocks:
    """``Linearizer.queue(key)`` over asyncio locks, for a test loop."""

    def __init__(self) -> None:
        self._locks: Dict[Any, asyncio.Lock] = {}

    @contextlib.asynccontextmanager
    async def queue(self, key: Any) -> AsyncIterator[None]:
        async with self._locks.setdefault(key, asyncio.Lock()):
            yield


class World:
    """Rooms, memberships and records, as the hook reads them."""

    def __init__(self) -> None:
        self.state: Dict[str, Dict[Tuple[str, str], Any]] = {}
        self.events: Dict[str, Any] = {}
        self.managing: Dict[str, List[str]] = {}
        self.admins: Set[Tuple[str, str]] = set()
        self.left: List[Tuple[str, str, str]] = []
        self.jobs: List[Any] = []
        self.fail_rooms: Set[str] = set()
        self.gone: Set[str] = set()
        for course in (COURSE, OTHER):
            self.room(course, "m.space", ADMIN)
        self.room(CHAT, None, ADMIN)
        self.room(OWN_ANALYTICS, "p.analytics", ADMIN)
        self.join(ADMIN, OWN_ANALYTICS)
        self.join(ADMIN, OTHER)

    def room(self, room: str, kind: Optional[str], creator: str) -> None:
        self.state[room] = {("m.room.create", ""): create(kind, creator, room)}

    def join(self, user: str, room: str, **content: Any) -> None:
        self.member(user, room, "join", content=content)

    def member(
        self,
        user: str,
        room: str,
        membership: str,
        *,
        sender: Optional[str] = None,
        content: Optional[Dict[str, Any]] = None,
        replaces: Optional[str] = None,
    ) -> Any:
        event_id = f"${room}/{user}/{len(self.events)}"
        event = ev(
            "m.room.member",
            {"membership": membership, **(content or {})},
            room=room,
            state_key=user,
            sender=sender or user,
            event_id=event_id,
            replaces=replaces,
        )
        self.events[event_id] = event
        self.state[room][("m.room.member", user)] = event
        return event

    def shared(
        self,
        room: str,
        student: str,
        marks: Dict[str, Any],
        *,
        sender: Optional[str] = None,
        user: str = ADMIN,
    ) -> None:
        """``user`` joined ``student``'s analytics ``room`` by an invite
        ``sender`` (the student) marked with ``marks``."""
        if room not in self.state:
            self.room(room, "p.analytics", student)
            self.join(student, room)
        invite = self.member(
            user, room, "invite", sender=sender or student, content=marks
        )
        self.member(user, room, "join", replaces=invite.event_id)

    # --- the reads ---

    async def get_room_state(self, room: str, event_filter: Any) -> Dict:
        if room in self.fail_rooms:
            raise RuntimeError("read failed")
        wanted = set(event_filter)
        return {
            k: v
            for k, v in self.state[room].items()
            if k in wanted or (k[0], None) in wanted
        }

    async def rooms_for(self, user: str, memberships: List[str]) -> List[Any]:
        return [
            SimpleNamespace(room_id=room, membership=m.content["membership"])
            for room, state in self.state.items()
            if (m := state.get(("m.room.member", user))) is not None
            and m.content["membership"] in memberships
        ]

    async def get_event(self, event_id: str, **_: Any) -> Optional[Any]:
        return self.events.get(event_id)

    async def joined_rooms(self, user: str) -> frozenset:
        return frozenset(r.room_id for r in await self.rooms_for(user, ["join"]))

    async def deactivated(self, user: str) -> bool:
        return user in self.gone

    async def managing_courses(self, users: List[str]) -> Dict[str, List[str]]:
        return {u: self.managing[u] for u in users if self.managing.get(u)}

    async def is_course_admin(self, room: str, user: str) -> bool:
        return (room, user) in self.admins

    async def set_membership(
        self, api: Any, sender: str, target: str, room: str, membership: str, **kw: Any
    ) -> None:
        self.left.append((sender, target, room))
        self.member(target, room, membership)


class _Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.w = World()
        main = SimpleNamespace(
            get_user_deactivated_status=self.w.deactivated,
            get_rooms_for_local_user_where_membership_is=self.w.rooms_for,
            get_event=self.w.get_event,
            get_rooms_for_user=self.w.joined_rooms,
        )
        api = MagicMock()
        api._hs.get_datastores.return_value.main = main
        api.is_mine = lambda user: user.endswith(":hs")
        api.get_room_state = self.w.get_room_state
        api.run_as_background_process = lambda _d, f, *a: self.w.jobs.append(f(*a))
        self.hook = AdminDeparture(api, self.w, self.w)
        # Synapse's Linearizer waits on Twisted deferreds, which an asyncio
        # test loop cannot drive.
        for patcher in (
            patch.object(self.hook, "_lock", AsyncioLocks()),
            patch(SET_MEMBERSHIP, self.w.set_membership),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def run_jobs(self) -> None:
        while self.w.jobs:
            await self.w.jobs.pop(0)

    def student_in(self, *courses: str, student: str = STUDENT) -> None:
        for course in courses:
            self.w.join(student, course)


class NoLongerAdminTest(unittest.TestCase):
    def test_lowered_or_taken_off_the_list(self) -> None:
        old = {"users": {"@a:hs": 100, "@b:hs": 100, "@c:hs": 100, "@d:hs": 50}}
        new = {"users": {"@a:hs": 50, "@c:hs": 100, "@d:hs": 100}}
        self.assertEqual(no_longer_admin(old, new), ["@a:hs", "@b:hs"])

    def test_a_default_lowered_lowers_the_members_it_set(self) -> None:
        old = {"users_default": 100, "users": {"@low:hs": 0}}
        new = {"users_default": 0, "users": {"@kept:hs": 100}}
        members = ["@a:hs", "@kept:hs", "@low:hs"]
        self.assertEqual(no_longer_admin(old, new, members), ["@a:hs"])
        # Raised by the default, then named below it.
        self.assertEqual(
            no_longer_admin(
                {"users_default": 100}, {"users_default": 100, "users": {"@b:hs": 0}}
            ),
            ["@b:hs"],
        )

    def test_a_level_above_admin_lowered_to_admin_is_still_admin(self) -> None:
        old = {"users": {"@owner:hs": 150}}
        self.assertEqual(no_longer_admin(old, {"users": {"@owner:hs": 100}}), [])
        self.assertEqual(
            no_longer_admin(old, {"users": {"@owner:hs": 99}}), ["@owner:hs"]
        )

    def test_a_bot_and_a_first_levels_event_are_not_departures(self) -> None:
        self.assertEqual(
            no_longer_admin({"users": {"@bot:hs": 100}}, {"users": {}}), []
        )
        self.assertEqual(no_longer_admin(None, {"users": {}}), [])


class TriggerTest(_Case):
    """Which events start the work: decided from the event and the state the
    hook is given, the work itself in the background."""

    def course_state(self, level: int, kind: Optional[str] = "m.space") -> Dict:
        return {
            ("m.room.create", ""): create(kind, "@creator:hs", COURSE),
            ("m.room.power_levels", ""): ev(
                "m.room.power_levels", {"users": {ADMIN: level}}
            ),
        }

    async def started(self, event: Any, state: Dict) -> bool:
        await self.hook.on_new_event(event, state)
        started = bool(self.w.jobs)
        for job in self.w.jobs:
            job.close()
        self.w.jobs.clear()
        return started

    async def test_an_admins_leave_removal_or_ban_starts_it(self) -> None:
        for membership, sender in (
            ("leave", ADMIN),
            ("leave", "@teacher:hs"),
            ("ban", "@teacher:hs"),
        ):
            event = ev(
                "m.room.member",
                {"membership": membership},
                state_key=ADMIN,
                sender=sender,
            )
            self.assertTrue(await self.started(event, self.course_state(100)))

    async def test_anything_else_does_not(self) -> None:
        leave = ev("m.room.member", {"membership": "leave"}, state_key=ADMIN)
        # A member below admin, a room that is no course, a join.
        self.assertFalse(await self.started(leave, self.course_state(50)))
        self.assertFalse(await self.started(leave, self.course_state(100, None)))
        join = ev("m.room.member", {"membership": "join"}, state_key=ADMIN)
        self.assertFalse(await self.started(join, self.course_state(100)))
        # Someone of another server, or a bot.
        for user in ("@admin:elsewhere", "@bot:hs"):
            gone = ev("m.room.member", {"membership": "leave"}, state_key=user)
            state = self.course_state(100)
            state[("m.room.power_levels", "")] = ev(
                "m.room.power_levels", {"users": {user: 100}}
            )
            self.assertFalse(await self.started(gone, state))

    async def test_a_courses_power_levels_start_it(self) -> None:
        levels = ev("m.room.power_levels", {"users": {}})
        self.assertTrue(await self.started(levels, self.course_state(100)))
        self.assertFalse(await self.started(levels, self.course_state(100, None)))

    async def test_a_failure_never_reaches_the_event(self) -> None:
        leave = ev("m.room.member", {"membership": "leave"}, state_key=ADMIN)
        state = self.course_state(100)
        # A level Synapse cannot read.
        state[("m.room.power_levels", "")] = ev(
            "m.room.power_levels", {"users": {ADMIN: "a lot"}}
        )
        with (
            patch.object(report, "sentry_sdk") as sentry,
            self.assertLogs(report.logger, "WARNING"),
        ):
            await self.hook.on_new_event(leave, state)
        self.assertEqual(self.w.jobs, [])
        sentry.capture_message.assert_called_once()


class LeftTest(_Case):
    """A course admin's leave: only one who had joined."""

    def departure(self, before: str) -> Any:
        prior = self.w.member(ADMIN, COURSE, before)
        return self.w.member(
            ADMIN, COURSE, "leave", sender="@teacher:hs", replaces=prior.event_id
        )

    async def test_a_joined_admin_removed_leaves_the_course_share(self) -> None:
        self.student_in(COURSE)
        self.w.shared(ANALYTICS, STUDENT, {SHARED_WHILE_MANAGED_BY: COURSE})
        await self.hook.left(self.departure("join"))
        self.assertEqual(self.w.left, [(ADMIN, ADMIN, ANALYTICS)])

    async def test_an_invite_declined_is_no_departure(self) -> None:
        self.student_in(COURSE)
        self.w.shared(ANALYTICS, STUDENT, {SHARED_WHILE_MANAGED_BY: COURSE})
        await self.hook.left(self.departure("invite"))
        self.assertEqual(self.w.left, [])


class DemotedTest(_Case):
    async def test_each_local_admin_lowered_leaves(self) -> None:
        self.student_in(COURSE)
        self.w.shared(ANALYTICS, STUDENT, {REQUIRED_BY_COURSE: COURSE})
        prior = ev(
            "m.room.power_levels",
            {"users": {ADMIN: 100, "@far:elsewhere": 100, "@kept:hs": 100}},
            event_id="$old",
        )
        self.w.events["$old"] = prior
        lowered = ev(
            "m.room.power_levels",
            {"users": {ADMIN: 0, "@kept:hs": 100}},
            replaces="$old",
        )
        unshared: List[str] = []
        real = self.hook.unshare

        async def unshare(course: str, user: str) -> None:
            unshared.append(user)
            await real(course, user)

        with patch.object(self.hook, "unshare", unshare):
            await self.hook.demoted(lowered)
        self.assertEqual(unshared, [ADMIN])
        self.assertEqual(self.w.left, [(ADMIN, ADMIN, ANALYTICS)])

    async def test_a_default_lowered_reads_the_courses_members(self) -> None:
        self.student_in(COURSE)
        self.w.join(ADMIN, COURSE)
        self.w.shared(ANALYTICS, STUDENT, {REQUIRED_BY_COURSE: COURSE})
        self.w.events["$old"] = ev(
            "m.room.power_levels",
            {"users_default": 100, "users": {STUDENT: 0}},
            event_id="$old",
        )
        lowered = ev("m.room.power_levels", {"users_default": 0}, replaces="$old")
        await self.hook.demoted(lowered)
        self.assertEqual(self.w.left, [(ADMIN, ADMIN, ANALYTICS)])


class UnshareTest(_Case):
    """Which of the departed admin's rooms they leave."""

    async def test_the_managed_and_the_toggle_share_are_left(self) -> None:
        self.w.managing[STUDENT] = [COURSE]
        self.w.shared(ANALYTICS, STUDENT, {SHARED_WHILE_MANAGED_BY: COURSE})
        self.student_in(COURSE, student=MATE)
        self.w.shared(MATE_ANALYTICS, MATE, {REQUIRED_BY_COURSE: COURSE})
        await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(
            sorted(self.w.left),
            [(ADMIN, ADMIN, ANALYTICS), (ADMIN, ADMIN, MATE_ANALYTICS)],
        )

    async def test_an_invite_not_yet_joined_is_left_too(self) -> None:
        self.student_in(COURSE)
        self.w.room(ANALYTICS, "p.analytics", STUDENT)
        self.w.member(
            ADMIN,
            ANALYTICS,
            "invite",
            sender=STUDENT,
            content={REQUIRED_BY_COURSE: COURSE},
        )
        await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [(ADMIN, ADMIN, ANALYTICS)])

    async def test_a_share_the_student_gave_stays(self) -> None:
        self.student_in(COURSE)
        # Allowing a request: the student's own share, whichever cohort, and
        # whatever else the invite says.
        self.w.shared(
            ANALYTICS,
            STUDENT,
            {ALLOWED_BY_STUDENT: True, REQUIRED_BY_COURSE: COURSE},
        )
        # An invite with no course's mark: the student's own, or a toggle
        # share made before toggle invites were marked.
        self.student_in(COURSE, student=MATE)
        self.w.shared(MATE_ANALYTICS, MATE, {"reason": "p.analytics_request"})
        await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [])

    async def test_a_mark_someone_else_wrote_is_not_read(self) -> None:
        self.student_in(COURSE)
        self.w.shared(
            ANALYTICS,
            STUDENT,
            {SHARED_WHILE_MANAGED_BY: COURSE},
            sender="@intruder:hs",
        )
        await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [])

    async def test_their_own_rooms_and_other_rooms_are_left_alone(self) -> None:
        self.student_in(COURSE)
        # A chat of the student's, even with a course's mark on the invite.
        self.w.room(CHAT, None, STUDENT)
        self.w.join(STUDENT, CHAT)
        self.w.shared(CHAT, STUDENT, {REQUIRED_BY_COURSE: COURSE})
        await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [])

    async def test_still_admin_of_a_course_the_student_is_in_stays(self) -> None:
        self.student_in(COURSE, OTHER)
        self.w.admins.add((OTHER, ADMIN))
        self.w.shared(ANALYTICS, STUDENT, {REQUIRED_BY_COURSE: COURSE})
        await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [])

    async def test_still_admin_of_a_course_managing_the_student_stays(self) -> None:
        # Removed from the other course, which still manages them.
        self.student_in(COURSE)
        self.w.managing[STUDENT] = [OTHER]
        self.w.admins.add((OTHER, ADMIN))
        self.w.shared(ANALYTICS, STUDENT, {SHARED_WHILE_MANAGED_BY: COURSE})
        await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [])

    async def test_admin_of_a_course_without_the_student_does_not_keep_it(
        self,
    ) -> None:
        self.student_in(COURSE)
        self.w.admins.add((OTHER, ADMIN))
        self.w.shared(ANALYTICS, STUDENT, {REQUIRED_BY_COURSE: COURSE})
        await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [(ADMIN, ADMIN, ANALYTICS)])

    async def test_admin_again_by_the_time_it_runs_stays(self) -> None:
        # No departure any more: nothing is read, even for a student who has
        # left the course since (their app's to undo).
        self.w.admins.add((COURSE, ADMIN))
        self.w.join(ADMIN, COURSE)
        self.w.shared(ANALYTICS, STUDENT, {REQUIRED_BY_COURSE: COURSE})
        await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [])

    async def test_another_courses_share_ends_with_the_last_course(self) -> None:
        """Let in by the other course's share, which the student is also in:
        leaving the other course first keeps it, leaving this one ends it."""
        self.student_in(COURSE, OTHER)
        self.w.join(ADMIN, COURSE)
        self.w.admins.update({(COURSE, ADMIN), (OTHER, ADMIN)})
        self.w.shared(ANALYTICS, STUDENT, {REQUIRED_BY_COURSE: OTHER})
        self.w.admins.discard((OTHER, ADMIN))
        await self.hook.unshare(OTHER, ADMIN)
        self.assertEqual(self.w.left, [])
        self.w.admins.discard((COURSE, ADMIN))
        await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [(ADMIN, ADMIN, ANALYTICS)])

    async def test_an_account_being_deleted_is_left_to_synapse(self) -> None:
        self.student_in(COURSE)
        self.w.shared(ANALYTICS, STUDENT, {REQUIRED_BY_COURSE: COURSE})
        self.w.gone.add(ADMIN)
        await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [])

    async def test_a_share_for_a_student_of_no_concern_stays(self) -> None:
        # Another course's share of a student this course does not share.
        self.w.shared(ANALYTICS, STUDENT, {REQUIRED_BY_COURSE: OTHER})
        await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [])

    async def test_one_rooms_failure_is_reported_and_the_rest_go_on(self) -> None:
        self.student_in(COURSE)
        self.student_in(COURSE, student=MATE)
        self.w.shared(ANALYTICS, STUDENT, {REQUIRED_BY_COURSE: COURSE})
        self.w.shared(MATE_ANALYTICS, MATE, {REQUIRED_BY_COURSE: COURSE})
        real = self.w.set_membership

        async def flaky(api: Any, s: str, t: str, room: str, m: str, **kw: Any):
            if room == ANALYTICS:
                raise RuntimeError("refused")
            await real(api, s, t, room, m, **kw)

        with (
            patch(SET_MEMBERSHIP, flaky),
            patch.object(report, "sentry_sdk") as sentry,
            self.assertLogs(report.logger, "WARNING"),
        ):
            await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [(ADMIN, ADMIN, MATE_ANALYTICS)])
        sentry.capture_message.assert_called_once()
        self.assertEqual(
            sentry.capture_message.call_args.args,
            ("analytics unshare failed (RuntimeError)",),
        )

    async def test_a_failed_read_is_reported_and_the_rest_go_on(self) -> None:
        self.student_in(COURSE)
        self.student_in(COURSE, student=MATE)
        self.w.shared(ANALYTICS, STUDENT, {REQUIRED_BY_COURSE: COURSE})
        self.w.shared(MATE_ANALYTICS, MATE, {REQUIRED_BY_COURSE: COURSE})
        self.w.fail_rooms.add(ANALYTICS)
        with (
            patch.object(report, "sentry_sdk") as sentry,
            self.assertLogs(report.logger, "WARNING"),
        ):
            await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [(ADMIN, ADMIN, MATE_ANALYTICS)])
        sentry.capture_message.assert_called_once()

    async def test_the_reason_to_stay_is_read_for_each_room(self) -> None:
        """Made an admin of a course both students are in while the rooms
        are being left: the rooms not yet left stay."""
        self.student_in(COURSE, OTHER)
        self.student_in(COURSE, OTHER, student=MATE)
        self.w.member(ADMIN, OTHER, "leave")
        self.w.shared(ANALYTICS, STUDENT, {REQUIRED_BY_COURSE: COURSE})
        self.w.shared(MATE_ANALYTICS, MATE, {REQUIRED_BY_COURSE: COURSE})
        real = self.w.set_membership

        async def promoted_meanwhile(api: Any, *args: Any, **kw: Any) -> None:
            await real(api, *args, **kw)
            self.w.join(ADMIN, OTHER)
            self.w.admins.add((OTHER, ADMIN))

        with patch(SET_MEMBERSHIP, promoted_meanwhile):
            await self.hook.unshare(COURSE, ADMIN)
        self.assertEqual(self.w.left, [(ADMIN, ADMIN, ANALYTICS)])


if __name__ == "__main__":
    unittest.main()
