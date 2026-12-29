"""The parts of a course share (#482) a real homeserver does not reach on
demand: what outranks what, races with the student leaving, and a follower
that keeps its place. The feature itself is in ``test_course_share_e2e.py``."""

from __future__ import annotations

import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, AsyncIterator, Awaitable, Dict, List, Optional, Set, Tuple
from unittest import mock

from synapse.api.errors import Codes, SynapseError
from synapse.app.generic_worker import GenericWorkerStore
from synapse.handlers import message
from synapse.handlers.message import EventCreationHandler

from synapse_pangea_chat.course_share.follower import (
    CourseShareFollower,
    standing_changes,
)
from synapse_pangea_chat.course_share.share import (
    ALLOWED,
    ENDED,
    JOINED,
    MANAGED,
    CourseShare,
    Share,
    StudentRoom,
)
from synapse_pangea_chat.joined_via import JOINED_VIA, VIA_INSTRUCTOR
from synapse_pangea_chat.student_invitations import report
from synapse_pangea_chat.student_invitations.rooms import named_admins

COURSE = "!course:hs"
OTHER_COURSE = "!other:hs"
ROOM = "!analytics:hs"
STUDENT = "@student:hs"
ADMIN = "@admin:hs"


def _event(content: Any, ts: int = 1) -> Any:
    return SimpleNamespace(content=content, origin_server_ts=ts)


class TestShare(unittest.TestCase):
    def test_a_stronger_share_is_never_replaced(self) -> None:
        allowed = Share(ALLOWED, frozenset({"@a:hs"}))
        for weaker in (Share(JOINED), Share(MANAGED)):
            self.assertEqual(allowed.plus(weaker), allowed)
        self.assertEqual(Share(JOINED).plus(Share(MANAGED)), Share(MANAGED))
        self.assertEqual(
            allowed.plus(Share(ALLOWED, frozenset({"@b:hs"}))).content(),
            {"by": "allowed", "also": ["@a:hs", "@b:hs"]},
        )
        # An ended one starts afresh: whoever was let in by name asks again.
        self.assertEqual(ENDED.plus(Share(JOINED)), Share(JOINED))

    def test_what_is_not_a_share_reads_as_ended(self) -> None:
        for content in ({}, {"by": "teacher"}, {"by": None}, {"by": ["allowed"]}):
            self.assertEqual(Share.read(_event(content)), ENDED, content)
        self.assertEqual(
            Share.read(_event({"by": "allowed", "also": ("@a:hs", 7)})),
            Share(ALLOWED, frozenset({"@a:hs"})),
        )

    def test_a_request_lasts_until_the_course_is_shared_with(self) -> None:
        asked = Share.read(_event({"asked": ["@b:hs", "@a:hs", 7]}))
        self.assertEqual(asked, Share(asked=frozenset({"@a:hs", "@b:hs"})))
        self.assertEqual(asked.content(), {"asked": ["@a:hs", "@b:hs"]})
        self.assertEqual(asked.plus(Share(JOINED)).content(), {"by": "joined"})
        # One that shares has nothing left to ask.
        self.assertEqual(
            Share.read(_event({"by": "joined", "asked": ["@a:hs"]})), Share(JOINED)
        )


class TestStandingChanges(unittest.TestCase):
    def test_only_those_who_cross_admin(self) -> None:
        before = {"users": {"@out:hs": 100, "@same:hs": 100, "@up:hs": 0}}
        after = {"users": {"@same:hs": 150, "@up:hs": 100, "@mod:hs": 50}}
        self.assertEqual(
            standing_changes(before, after), {"@out:hs": True, "@up:hs": False}
        )
        self.assertEqual(
            standing_changes({}, after), {"@same:hs": False, "@up:hs": False}
        )
        # A default level of admin is every student's too, and names nobody.
        everyone = {"users": {"@odd:hs": "x", "@low:hs": 0}, "users_default": 100}
        self.assertEqual(standing_changes({}, everyone), {})
        self.assertEqual(named_admins(everyone, {"@creator:hs"}), {"@creator:hs"})


class _Locks:
    @asynccontextmanager
    async def _held(self) -> AsyncIterator[None]:
        yield

    def acquire_lock(self, _name: str, _key: str) -> Any:
        return self._held()


class TestWritingARecord(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.records: Dict[str, Share] = {OTHER_COURSE: ENDED}
        self.in_course = True
        self.managing: Set[str] = set()
        share: Any = CourseShare.__new__(CourseShare)
        share._locks = _Locks()
        share.store = SimpleNamespace(rooms=mock.AsyncMock(return_value=[ROOM]))
        share._language = mock.AsyncMock(return_value=None)

        async def room(_room_id: str) -> StudentRoom:
            return StudentRoom(ROOM, STUDENT, True, "es", dict(self.records))

        async def send(_room: StudentRoom, changes: Dict[str, Share]) -> None:
            self.records.update(changes)

        async def membership(_room_id: str, _person: str) -> Optional[str]:
            return "join" if self.in_course else "leave"

        async def manages(course: str, _student: str) -> bool:
            return course in self.managing

        share._room, share._send = room, send
        share._membership, share._manages = membership, manages
        share._room_for = mock.AsyncMock(return_value=ROOM)
        share.admins = mock.AsyncMock(return_value=frozenset({ADMIN}))
        share._knock = mock.AsyncMock()
        self.share: CourseShare = share

    async def test_an_allow_that_races_the_leave_shares_nothing(self) -> None:
        self.in_course = False
        for ended in ({}, {COURSE: ENDED}):
            self.records = {OTHER_COURSE: ENDED, **ended}
            self.assertFalse(await self.share.allowed(COURSE, ROOM, STUDENT))
            self.assertEqual(self.records, {OTHER_COURSE: ENDED, **ended})

    async def test_a_leave_caught_up_with_late_ends_no_newer_share(self) -> None:
        self.records[COURSE] = Share(ALLOWED, written_ms=20)
        # They came back, and shared again.
        await self.share.member_left(COURSE, STUDENT, left_ms=10)
        self.assertEqual(self.records[COURSE].by, ALLOWED)
        await self.share.member_left(COURSE, STUDENT, left_ms=30)
        self.assertEqual(self.records[COURSE], ENDED)
        # An Allow written just as they left: they are not in the course.
        self.records[COURSE] = Share(ALLOWED, written_ms=20)
        self.in_course = False
        await self.share.member_left(COURSE, STUDENT, left_ms=10)
        self.assertEqual(self.records[COURSE], ENDED)

    async def test_a_denial_caught_up_with_late_clears_no_newer_request(self) -> None:
        again = Share(asked=frozenset({ADMIN}), written_ms=20)
        self.records[COURSE] = again
        await self.share.knock_denied(COURSE, ROOM, STUDENT, denied_ms=10)
        self.assertEqual(self.records[COURSE], again)
        await self.share.knock_denied(COURSE, ROOM, STUDENT, denied_ms=30)
        self.assertEqual(self.records[COURSE], ENDED)
        # An old request, from before the record: there is nothing to write.
        self.records.clear()
        await self.share.knock_denied(COURSE, ROOM, STUDENT, denied_ms=30)
        self.assertEqual(self.records, {})

    async def test_a_request_written_after_a_join_does_not_undo_it(self) -> None:
        """The follower catches up with a join the course's setting makes a
        share; an ended record since says otherwise, a request does not."""
        for since, shares in ((Share(asked=frozenset({ADMIN})), True), (ENDED, False)):
            self.records[COURSE] = Share(asked=since.asked, written_ms=20)
            shared = await self.share._start(
                COURSE, ROOM, STUDENT, Share(JOINED), since_ms=10
            )
            self.assertEqual(shared, shares)

    async def test_graduation_ends_only_what_being_managed_shared(self) -> None:
        for held, stays in (
            (Share(MANAGED, written_ms=5), False),
            (Share(JOINED, written_ms=5), False),
            # Asked for since the graduation, on one run again.
            (Share(asked=frozenset({ADMIN}), written_ms=5), True),
            # Shared by their app since, on a graduation run again.
            (Share(JOINED, written_ms=15), True),
            (Share(ALLOWED, written_ms=5), True),
        ):
            self.records[COURSE] = held
            await self.share.graduated(COURSE, STUDENT, 10)
            self.assertEqual(self.records[COURSE], held if stays else ENDED, held)
        # Managed again before the graduation was done.
        self.records[COURSE] = Share(MANAGED)
        self.managing = {COURSE}
        await self.share.graduated(COURSE, STUDENT, 10)
        self.assertEqual(self.records[COURSE], Share(MANAGED))


class TestTheStepThatFailed(unittest.IsolatedAsyncioTestCase):
    """SYNAPSE-FB: Synapse refuses a record and an invite with the same
    errcode, so the report says which write it was, in a tag of its own."""

    def setUp(self) -> None:
        self.refused = SynapseError(403, f"refused {ADMIN}", Codes.FORBIDDEN)
        share: Any = CourseShare.__new__(CourseShare)
        share._api = SimpleNamespace(server_name="hs", is_mine=lambda _person: True)
        share._main = SimpleNamespace(
            get_prev_events_for_room=mock.AsyncMock(return_value=["$newest"])
        )
        share._events = SimpleNamespace(
            create_and_send_new_client_events=mock.AsyncMock(side_effect=self.refused)
        )
        share._locks = _Locks()
        share._room_for = mock.AsyncMock(return_value=ROOM)
        share._manages = mock.AsyncMock(return_value=True)
        self.share = share
        self.room(Share(JOINED))

    def room(self, record: Share, admin_is: Optional[str] = None) -> None:
        """The student's room, with ``admin_is`` the admin's place in it."""

        async def membership(room_id: str, person: str) -> Optional[str]:
            return admin_is if (room_id, person) == (ROOM, ADMIN) else "join"

        self.share._membership = membership
        self.share._room = mock.AsyncMock(
            return_value=StudentRoom(ROOM, STUDENT, True, "es", {COURSE: record})
        )
        self.share.is_admin = mock.AsyncMock(return_value=True)

    async def reported(
        self, failing: Awaitable[None], *, refuses: Optional[str] = None
    ) -> Dict[str, str]:
        """The tags of the one report ``failing`` makes, while Synapse refuses
        the membership ``refuses``."""

        async def set_membership(*args: Any, **_kwargs: Any) -> None:
            if args[4] == refuses:
                raise self.refused

        module = "synapse_pangea_chat.course_share.share"
        with (
            mock.patch(f"{module}.set_membership", set_membership),
            mock.patch(
                f"{module}.server_initiated_join",
                mock.AsyncMock(side_effect=self.refused if refuses == "join" else None),
            ),
            mock.patch(f"{module}.ensure_analytics_invite_push_rule", mock.AsyncMock()),
            mock.patch.object(report, "sentry_sdk") as sentry,
            self.assertLogs(report.logger, "WARNING"),
        ):
            await failing
        sentry.capture_message.assert_called_once()
        call = sentry.capture_message.call_args
        # The title is the same for every step, so they stay one issue.
        self.assertEqual(call.args, ("course share failed (SynapseError)",))
        self.assertNotIn("refused", str(call))
        return call.kwargs["tags"]

    async def test_letting_an_admin_in(self) -> None:
        for refuses in ("invite", "join"):
            tags = await self.reported(self.share._settle(ROOM, ADMIN), refuses=refuses)
            self.assertEqual(
                tags,
                {"http_status": "403", "errcode": "M_FORBIDDEN", "step": refuses},
            )

    async def test_putting_someone_out(self) -> None:
        self.room(ENDED, admin_is="join")
        tags = await self.reported(self.share._settle(ROOM, ADMIN), refuses="leave")
        self.assertEqual(tags["step"], "leave")

    async def test_a_knock(self) -> None:
        tags = await self.reported(
            self.share._knock(COURSE, ROOM, ADMIN), refuses="knock"
        )
        self.assertEqual(tags["step"], "knock")

    async def test_a_record_from_either_place_that_reports(self) -> None:
        self.share.store = SimpleNamespace(rooms=mock.AsyncMock(return_value=[ROOM]))
        self.share._language = mock.AsyncMock(return_value=None)
        for writes in (
            self.share.managed(COURSE, STUDENT),
            self.share.member_left(COURSE, STUDENT, left_ms=1),
        ):
            tags = await self.reported(writes)
            self.assertEqual(tags["step"], "record")

    async def test_a_failure_of_no_known_step_is_still_reported(self) -> None:
        self.share._room = mock.AsyncMock(side_effect=self.refused)
        for fails in (
            self.share.managed(COURSE, STUDENT),
            self.share._settle(ROOM, ADMIN),
        ):
            tags = await self.reported(fails)
            self.assertEqual(tags, {"http_status": "403", "errcode": "M_FORBIDDEN"})


class TestSendingFromAWorker(unittest.IsolatedAsyncioTestCase):
    """The follower and the analytics forwarder write records on a background
    worker. Its store lacks some of what the main process's has, and the E2E
    tests run one process, so here Synapse's own send runs on a stand-in that
    has the methods of the real worker store and no others."""

    async def test_the_records_are_sent_after_the_newest_event(self) -> None:
        store = mock.MagicMock(spec=GenericWorkerStore)
        # Newest first, as Synapse answers.
        store.get_prev_events_for_room.return_value = ["$newest", "$older"]
        events: Any = EventCreationHandler.__new__(EventCreationHandler)
        events.store = store
        events.hs = mock.MagicMock()
        events._storage_controllers = mock.MagicMock()
        state = events._storage_controllers.state
        state.get_state_group_for_events = mock.AsyncMock(
            side_effect=lambda event_ids: dict.fromkeys(event_ids, 1)
        )
        state.get_state_ids_for_group = mock.AsyncMock(return_value={})
        sent: List[Tuple[str, Any, List[str]]] = []

        async def create_event(**made: Any) -> Tuple[Any, Any]:
            fields = made["event_dict"]
            sent.append(
                (fields["state_key"], fields["content"], made["prev_event_ids"])
            )
            return (
                SimpleNamespace(
                    event_id=f"$sent{len(sent)}",
                    depth=len(sent),
                    type=fields["type"],
                    state_key=fields["state_key"],
                    is_state=lambda: True,
                ),
                None,
            )

        events.create_event = create_event
        events.handle_new_client_event = mock.AsyncMock()

        share: Any = CourseShare.__new__(CourseShare)
        share._api = SimpleNamespace(server_name="hs")
        share._main, share._events = store, events
        with mock.patch.object(
            message.UnpersistedEventContext,
            "batch_persist_unpersisted_contexts",
            mock.AsyncMock(return_value=[]),
        ):
            await share._send(
                StudentRoom(ROOM, STUDENT, True, "es", {}),
                {COURSE: Share(ALLOWED), OTHER_COURSE: ENDED},
            )

        # One batch, each after the one before it.
        self.assertEqual(
            sent,
            [
                (COURSE, {"by": "allowed"}, ["$newest"]),
                (OTHER_COURSE, {}, ["$sent1"]),
            ],
        )
        events.handle_new_client_event.assert_awaited_once()


class TestAReturningAdmin(unittest.IsolatedAsyncioTestCase):
    """Whoever comes back is a Member, though their old level is live until
    rejoin_as_member lowers it: it opens no student's room meanwhile."""

    async def standing(
        self, *, before: str = "leave", via: str = "", sole: bool = False
    ) -> bool:
        """Whether the join is followed as an admin's, not a Member's."""
        prior = SimpleNamespace(content={"membership": before}, unsigned={})
        join = SimpleNamespace(
            content={"membership": "join", **({JOINED_VIA: via} if via else {})},
            unsigned={"replaces_state": "$prior"},
        )
        share: Any = mock.MagicMock(
            is_admin=mock.AsyncMock(return_value=True),
            standing_changed=mock.AsyncMock(),
            member_joined=mock.AsyncMock(),
        )
        api = mock.MagicMock()
        api._hs.get_datastores.return_value.main.get_event = mock.AsyncMock(
            return_value=prior
        )
        follower = CourseShareFollower(api, share)
        delta = SimpleNamespace(room_id=COURSE, state_key=ADMIN)
        with mock.patch(
            "synapse_pangea_chat.course_share.follower.sole_teacher",
            mock.AsyncMock(return_value=sole),
        ):
            await follower._member_changed(delta, prior, join)
        self.assertNotEqual(
            share.standing_changed.await_count, share.member_joined.await_count
        )
        return bool(share.standing_changed.await_count)

    async def test_their_old_level_lets_them_in_nowhere(self) -> None:
        self.assertFalse(await self.standing())
        self.assertFalse(await self.standing(before="ban"))

    async def test_a_role_the_join_keeps_does(self) -> None:
        # A first join by invitation, an admin code, the course's only teacher.
        self.assertTrue(await self.standing(before="invite"))
        self.assertTrue(await self.standing(via=VIA_INSTRUCTOR))
        self.assertTrue(await self.standing(sole=True))


class TestFollower(unittest.IsolatedAsyncioTestCase):
    """What Synapse is briefly unable to do is tried again from the same
    place; what it refuses for good is reported and passed over."""

    def follower(self, failures: List[Exception]) -> Tuple[Any, List[int], List[str]]:
        saved: List[int] = []
        settled: List[str] = []
        share: Any = CourseShare.__new__(CourseShare)

        async def settle(room_id: str, person: str, _was: Any = None) -> None:
            if failures:
                raise failures.pop(0)
            settled.append(person)

        async def save(position: int) -> None:
            saved.append(position)

        share.settle = settle
        share.admins = mock.AsyncMock(return_value=frozenset({ADMIN}))
        share.store = SimpleNamespace(start=mock.AsyncMock(return_value=4), save=save)
        delta = SimpleNamespace(
            stream_id=5,
            room_id=ROOM,
            event_type="pangea.course_share",
            state_key=COURSE,
            event_id=None,
            prev_event_id=None,
        )
        main = SimpleNamespace(
            get_room_max_stream_ordering=lambda: 5,
            get_partial_current_state_deltas=mock.AsyncMock(return_value=(5, [delta])),
        )
        api = mock.MagicMock(sleep=mock.AsyncMock())
        api._hs.get_datastores.return_value.main = main
        return CourseShareFollower(api, share), saved, settled

    async def test_it_keeps_its_place_until_the_change_is_done(self) -> None:
        busy = SynapseError(429, "slow down", Codes.LIMIT_EXCEEDED)
        follower, saved, settled = self.follower([ConnectionError(), busy])
        follower._woken = True
        with (
            mock.patch(
                "synapse_pangea_chat.course_share.follower.report_failure"
            ) as reported,
            self.assertLogs("synapse.module.synapse_pangea_chat.course_share"),
        ):
            await follower._drain()
        self.assertEqual((saved, settled), ([5], [ADMIN]))
        self.assertEqual(reported.call_count, 2)
        waits = [call.args[0] for call in follower._api.sleep.await_args_list]
        self.assertEqual(waits[:2], [1.0, 2.0])

    async def test_a_request_moves_nobody(self) -> None:
        """Nor does its answer, unless that is a share."""
        asked, shared = _event({"asked": [ADMIN]}), _event({"by": "allowed"})
        for before, after, moves in (
            (None, asked, False),
            (asked, _event({}), False),
            (asked, shared, True),
            (shared, _event({}), True),
            # Ended with none before: whoever is there leaves.
            (None, _event({}), True),
        ):
            with self.subTest(before=before, after=after):
                follower, _, settled = self.follower([])
                events = {"$before": before, "$after": after}
                follower._main.get_event = mock.AsyncMock(
                    side_effect=lambda event_id, **_: events[event_id]
                )
                await follower._handle(
                    SimpleNamespace(
                        room_id=ROOM,
                        event_type="pangea.course_share",
                        state_key=COURSE,
                        event_id="$after",
                        prev_event_id="$before",
                    )
                )
                self.assertEqual(settled, [ADMIN] if moves else [])

    async def test_it_wakes_when_the_stream_moves(self) -> None:
        """Not on the event itself: one saved while an earlier one is still
        being saved is not readable yet, and nothing would wake it again."""
        follower, saved, _ = self.follower([])
        notifier = follower._api._hs.get_notifier.return_value
        (moved,) = notifier.add_replication_callback.call_args.args
        moved()
        drain = follower._api.run_as_background_process.call_args.args[1]
        await drain()
        self.assertEqual(saved, [5])

    async def test_which_rooms_that_are_gone_were_a_course(self) -> None:
        """A space with a plan, emptied or not: its students share with it. A
        purge may have taken every event."""
        space, plan = _event({"type": "m.space"}), _event({"uuid": "quest"})
        for what, create, plan_key, plan_event, course in (
            ("a course", space, "", plan, True),
            ("an emptied course", space, "", _event({}), True),
            ("a course, purged", None, "", None, True),
            ("an ordinary room with a plan", _event({}), "", plan, False),
            ("a space with a plan under another key", space, "x", plan, False),
        ):
            with self.subTest(what):
                follower, saved, _ = self.follower([])
                share, main = follower._share, follower._main
                share.course_deleted = mock.AsyncMock()
                share.is_course = mock.AsyncMock(return_value=False)
                share.is_analytics_room = mock.AsyncMock(return_value=False)
                follower._api.is_mine = lambda user: user.endswith(":hs")
                events = {"$m.room.create": create, "$pangea.course_plan": plan_event}
                main.get_event = mock.AsyncMock(
                    side_effect=lambda event_id, **_: events.get(event_id)
                )
                people = (ADMIN, STUDENT, "@bot:hs", "@far:away")
                main.get_partial_current_state_deltas.return_value = (
                    5,
                    [
                        SimpleNamespace(
                            stream_id=5,
                            room_id=COURSE,
                            event_type=kind,
                            state_key=key,
                            event_id=None,
                            prev_event_id=f"${kind}",
                        )
                        for kind, key in (
                            ("m.room.create", ""),
                            ("pangea.course_plan", plan_key),
                            *(("m.room.member", user) for user in people),
                        )
                    ],
                )
                await follower._step()
                self.assertEqual(
                    share.course_deleted.await_args_list,
                    [mock.call(COURSE, {ADMIN, STUDENT})] if course else [],
                )
                self.assertEqual(saved, [5])

    async def test_which_rooms_changes_are_followed_in(self) -> None:
        """The same rule for a room that is still there."""
        plan, emptied = _event({"uuid": "quest"}), _event({})
        for what, room_type, plan_event, followed in (
            ("a course", "m.space", plan, True),
            ("an emptied course", "m.space", emptied, True),
            ("a space with no plan", "m.space", None, False),
            ("an ordinary room with a plan", None, plan, False),
        ):
            with self.subTest(what):
                follower, _, _ = self.follower([])
                share = follower._share
                state = {("m.room.create", ""): _event({"type": room_type})}
                if plan_event is not None:
                    state[("pangea.course_plan", "")] = plan_event
                share._api = SimpleNamespace(
                    get_room_state=mock.AsyncMock(return_value=state)
                )
                share._main = SimpleNamespace(
                    bulk_get_room_type=mock.AsyncMock(return_value={COURSE: room_type})
                )
                follower._member_changed = mock.AsyncMock()
                delta = SimpleNamespace(
                    room_id=COURSE,
                    event_type="m.room.member",
                    state_key=ADMIN,
                    event_id=None,
                    prev_event_id=None,
                )
                self.assertEqual(await follower._handle(delta), followed)
                self.assertEqual(follower._member_changed.await_count, int(followed))

    async def test_a_refusal_for_good_is_reported_and_passed_over(self) -> None:
        """SYNAPSE-F3: the report keeps the error's type, status and errcode,
        with no ids in its title."""
        refused = SynapseError(403, f"refused {ADMIN}", Codes.FORBIDDEN)
        follower, saved, settled = self.follower([refused])
        with (
            mock.patch.object(report, "sentry_sdk") as sentry,
            self.assertLogs(report.logger, "WARNING"),
        ):
            await follower._step()
        self.assertEqual((saved, settled), ([5], []))
        sentry.capture_message.assert_called_once()
        call = sentry.capture_message.call_args
        self.assertEqual(call.args, ("course share failed (SynapseError)",))
        self.assertEqual(
            call.kwargs["tags"], {"http_status": "403", "errcode": "M_FORBIDDEN"}
        )


if __name__ == "__main__":
    unittest.main()
