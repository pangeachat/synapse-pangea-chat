"""Protected courses (pangeachat/.github#799): the course management event
and its rules, the record and ledger rows a Protected course's memberships
write, managing the members it already has, and a claim that asks no one.

Over the real store on an in-memory database, with Synapse's surfaces as
doubles; the routes against a real homeserver are in
``test_protected_courses_e2e.py``.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple, cast
from unittest.mock import patch

from synapse_pangea_chat.joined_via import JOINED_VIA, module_write
from synapse_pangea_chat.student_invitations import protected_api
from synapse_pangea_chat.student_invitations.controls import Controls
from synapse_pangea_chat.student_invitations.membership_callback import (
    MembershipRelease,
)
from synapse_pangea_chat.student_invitations.protected import (
    COURSE_MANAGEMENT,
    ManagedMembership,
    ProtectedRules,
    how_joined,
    management,
)
from synapse_pangea_chat.student_invitations.protected_api import (
    ProtectedCourseHandlers,
)
from synapse_pangea_chat.student_invitations.verified_educators import (
    VerificationUnavailable,
)
from tests.test_seat_invitations_unit import (
    INVITED,
    INVITED_KEY,
    OTHER,
    ROOM,
    STUDENT,
    TEACHER,
    THIRD,
    Harness,
)

PROTECTED = {"protected": True}
LATER = 10**14  # after any record a test writes with the real clock


def event(
    type: str,
    content: Dict[str, Any],
    *,
    state_key: Optional[str] = "",
    sender: str = TEACHER,
    event_id: str = "$e",
    replaces: Optional[str] = None,
    prev_content: Optional[Dict[str, Any]] = None,
    ts: int = 100,
    redacts: Optional[str] = None,
) -> Any:
    unsigned: Dict[str, Any] = {}
    if replaces is not None:
        unsigned["replaces_state"] = replaces
    if prev_content is not None:
        unsigned["prev_content"] = prev_content
    return SimpleNamespace(
        type=type,
        content=content,
        state_key=state_key,
        get_state_key=lambda: state_key,
        sender=sender,
        room_id=ROOM,
        event_id=event_id,
        unsigned=unsigned,
        origin_server_ts=ts,
        redacts=redacts,
    )


def member(
    user: str, membership: str, *, sender: Optional[str] = None, **kw: Any
) -> Any:
    content = {"membership": membership, **kw.pop("content", {})}
    return event("m.room.member", content, state_key=user, sender=sender or user, **kw)


def state(protected: bool) -> Dict[Tuple[str, str], Any]:
    return {(COURSE_MANAGEMENT, ""): event(COURSE_MANAGEMENT, {"protected": protected})}


class EventsMain:
    """``get_event`` over a dict of events by id, on the harness's main."""

    def __init__(self, main: Any) -> None:
        self.events: Dict[str, Any] = {}
        main.get_event = self.get_event

    async def get_event(self, event_id: str, **_: Any) -> Optional[Any]:
        return self.events.get(event_id)

    def add(self, *events: Any) -> None:
        for e in events:
            self.events[e.event_id] = e


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.h = Harness()
        self.h.api._hs.get_datastores.return_value.main = self.h.main
        self.events = EventsMain(self.h.main)
        self.store = self.h.store

    async def ledger(
        self,
    ) -> List[Tuple[Optional[str], str, str, Optional[str], Optional[str]]]:
        rows = await self.h.managed_events()
        return [
            (e["user_id"], e["actor"], e["action"], e["via"], e["detail"])
            for e in reversed(rows)
        ]


async def asked_before(store: Any, *user_ids: str, status: str = "asked") -> None:
    """Records an earlier build left: it asked a course's existing members."""

    def write(txn: Any) -> None:
        for user_id in user_ids:
            txn.execute(
                "INSERT INTO pangea_managed_account (user_id, course_room_id,"
                " created_at_ms, status, joined_via, joined_at_ms)"
                " VALUES (?, ?, 4, ?, 'invite', 3)",
                (user_id, ROOM, status),
            )

    await store.ensure()
    await store.db.runInteraction("asked_before", write)


class TestManagedStudentCannotLeave(_Base):
    """A managed student cannot leave the course that manages them; support
    removes them instead, and deleting the account still parts it from the
    course (managed-accounts.instructions.md)."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.rules = ProtectedRules(self.h.api, self.store, self.h.admins)
        self.deactivated: set = set()

        async def deactivated(user_id: str) -> bool:
            return user_id in self.deactivated

        self.h.main.get_user_deactivated_status = deactivated
        await self.store.start_managed(
            ROOM, STUDENT, actor="system", via="email", joined_at_ms=1, now_ms=2
        )

    async def allowed(
        self, e: Any, *, protected: bool = True, joined: bool = True
    ) -> bool:
        given = state(protected)
        if joined:
            given[("m.room.member", e.state_key)] = member(e.state_key, "join")
        ok, replacement = await self.rules.check_event_allowed(e, given)
        self.assertIsNone(replacement)
        return ok

    async def test_their_own_leave_is_refused(self):
        self.assertFalse(await self.allowed(member(STUDENT, "leave")))

    async def test_what_is_still_allowed(self):
        # Removed by an admin or support, an unmanaged member, a course that
        # is not Protected, withdrawing a knock, and the module's own write.
        self.assertTrue(await self.allowed(member(STUDENT, "leave", sender=TEACHER)))
        self.assertTrue(await self.allowed(member(OTHER, "leave")))
        self.assertTrue(await self.allowed(member(STUDENT, "leave"), protected=False))
        self.assertTrue(await self.allowed(member(STUDENT, "leave"), joined=False))
        with module_write():
            self.assertTrue(await self.allowed(member(STUDENT, "leave")))

    async def test_a_deleted_account_leaves(self):
        self.deactivated.add(STUDENT)
        self.assertTrue(await self.allowed(member(STUDENT, "leave")))

    async def test_an_admin_or_a_graduate_leaves(self):
        self.h.admins.admins.add((ROOM, STUDENT))
        self.assertTrue(await self.allowed(member(STUDENT, "leave")))
        self.h.admins.admins.discard((ROOM, STUDENT))
        await self.store.graduate(ROOM, [STUDENT], TEACHER, 3)
        self.assertTrue(await self.allowed(member(STUDENT, "leave")))

    async def test_an_unreadable_record_refuses(self):
        async def broken(*_: Any) -> None:
            raise RuntimeError("db down")

        self.store.managed_record = broken  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            await self.allowed(member(STUDENT, "leave"))


class TestManagementContent(unittest.TestCase):
    def test_defaults_outside_off_in_course_on_and_malformed_values_ignored(self):
        self.assertEqual(
            management({"protected": "yes", "outside": {"dms": 1, "calls": True}}),
            {
                "protected": False,
                "outside": {
                    "other_courses": False,
                    "dms": False,
                    "calls": True,
                    "media": True,
                },
                "in_course": {
                    "other_courses": True,
                    "dms": True,
                    "calls": True,
                    "media": True,
                },
            },
        )
        self.assertTrue(management(PROTECTED)["protected"])
        self.assertFalse(management(None)["protected"])

    def test_media_is_on_in_both_groups_unless_the_event_turns_it_off(self):
        # A course Protected before the media controls has no key: on, both
        # outside and in the course, unlike the other outside controls.
        view = management(PROTECTED)
        self.assertEqual(
            (view["outside"]["media"], view["in_course"]["media"]), (True, True)
        )
        self.assertNotIn("media", view)
        view = management(
            {
                "protected": True,
                "outside": {"media": False},
                "in_course": {"media": "no"},
            }
        )
        self.assertEqual(
            (view["outside"]["media"], view["in_course"]["media"]), (False, True)
        )


class TestRules(_Base):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.rules = ProtectedRules(self.h.api)

    async def allowed(self, e: Any, protected: bool = True) -> bool:
        ok, replacement = await self.rules.check_event_allowed(e, state(protected))
        self.assertIsNone(replacement)
        return ok

    async def test_only_the_module_writes_the_event_or_names_a_join(self):
        flag = event(COURSE_MANAGEMENT, {"protected": False})
        named = member(STUDENT, "join", content={JOINED_VIA: "claim"})
        for e in (flag, named):
            self.assertFalse(await self.allowed(e, protected=False))
            with module_write():
                self.assertTrue(await self.allowed(e, protected=False))
        self.assertTrue(await self.allowed(member(STUDENT, "join")))

    async def test_a_protected_course_keeps_knock(self):
        for rule, protected, ok in (
            ("public", True, False),
            ("invite", True, False),
            ("knock", True, True),
            ("public", False, True),
        ):
            e = event("m.room.join_rules", {"join_rule": rule, "access_code": "c"})
            self.assertEqual(await self.allowed(e, protected), ok, (rule, protected))

    async def test_the_event_and_a_protected_courses_join_rule_cannot_be_redacted(
        self,
    ):
        self.events.add(
            event(COURSE_MANAGEMENT, PROTECTED, event_id="$flag"),
            event("m.room.join_rules", {"join_rule": "knock"}, event_id="$rules"),
            event("m.room.name", {"name": "x"}, event_id="$name"),
        )
        for target, protected, ok in (
            ("$flag", True, False),
            ("$rules", True, False),
            ("$rules", False, True),
            ("$name", True, True),
            ("$gone", True, True),
        ):
            e = event("m.room.redaction", {}, state_key=None, redacts=target)
            self.assertEqual(await self.allowed(e, protected), ok, target)

    async def test_a_protected_course_always_requires_analytics_access(self):
        settings = "pangea.course_settings"
        for content, protected, ok in (
            ({"require_analytics_access": False}, True, False),
            ({}, True, False),
            ({"require_analytics_access": "yes"}, True, False),
            ({"require_analytics_access": True, "central": True}, True, True),
            ({"require_analytics_access": False}, False, True),
        ):
            e = event(settings, content)
            self.assertEqual(await self.allowed(e, protected), ok, (content, protected))
            # Not even the module turns it off.
            with module_write():
                self.assertEqual(await self.allowed(e, protected), ok)
        self.events.add(
            event(settings, {"require_analytics_access": True}, event_id="$s")
        )
        redaction = event("m.room.redaction", {}, state_key=None, redacts="$s")
        self.assertFalse(await self.allowed(redaction, True))
        self.assertTrue(await self.allowed(redaction, False))

    async def test_a_course_is_protected_only_once_it_requires_analytics(self):
        flag = event(COURSE_MANAGEMENT, PROTECTED)
        settings = ("pangea.course_settings", "")
        for content, ok in (
            (None, False),
            ({"require_analytics_access": False}, False),
            ({"require_analytics_access": True}, True),
        ):
            given = state(False)
            if content is not None:
                given[settings] = event(settings[0], content)
            with module_write():
                allowed, _ = await self.rules.check_event_allowed(flag, given)
            self.assertEqual(allowed, ok, content)

    async def test_a_protected_course_is_never_listed(self):
        check = self.rules.check_visibility_can_be_modified
        self.assertFalse(await check(ROOM, state(True), "public"))
        self.assertTrue(await check(ROOM, state(True), "private"))
        self.assertTrue(await check(ROOM, state(False), "public"))


class TestHowJoined(_Base):
    async def test_named_join_named_invite_request_invite_and_profile_changes(self):
        main = self.h.main
        named = member(STUDENT, "join", content={JOINED_VIA: "claim"}, ts=5)
        self.assertEqual(await how_joined(main, named), ("claim", 5))
        self.events.add(
            member(STUDENT, "invite", event_id="$code", content={JOINED_VIA: "code"}),
            member(
                STUDENT, "invite", event_id="$req", prev_content={"membership": "knock"}
            ),
            member(STUDENT, "invite", event_id="$inv"),
            member(STUDENT, "join", event_id="$join", replaces="$req", ts=7),
        )
        for replaces, via in (
            ("$code", "code"),
            ("$req", "request"),
            ("$inv", "invite"),
            (None, "unknown"),
        ):
            join = member(STUDENT, "join", replaces=replaces, ts=9)
            self.assertEqual(await how_joined(main, join), (via, 9), replaces)
        # A display name change is followed back to the join it follows.
        profile = member(STUDENT, "join", replaces="$join", ts=20)
        self.assertEqual(await how_joined(main, profile), ("request", 7))

    async def test_a_mark_of_any_type_names_no_path(self):
        """Another server can put any JSON in the join or the invitation."""
        for odd in ({"a": 1}, ["claim"], 1, None):
            with self.subTest(odd=odd):
                mark = {JOINED_VIA: odd}
                self.events.add(member(STUDENT, "invite", event_id="$i", content=mark))
                join = member(STUDENT, "join", replaces="$i", content=mark, ts=9)
                self.assertEqual(await how_joined(self.h.main, join), ("invite", 9))


class TestJoinRecords(_Base):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.regained: List[Tuple[str, str]] = []
        self.callback = ManagedMembership(
            self.h.api,
            self.store,
            self.h.claims.unmanaged,
            lambda room, user: self.regained.append((room, user)),
        )
        self.events.add(
            member(STUDENT, "invite", event_id="$code", content={JOINED_VIA: "code"})
        )

    async def on(self, e: Any, protected: bool = True) -> None:
        self.h.main.membership[(ROOM, e.state_key)] = e.content["membership"]
        await self.callback.on_new_event(e, state(protected))

    async def test_any_join_of_a_protected_course_manages_and_records_how(self):
        await self.on(member(STUDENT, "join", replaces="$code", ts=5))
        record = await self.store.managed_record(STUDENT, ROOM)
        assert record is not None
        self.assertEqual(
            (record["status"], record["joined_via"], record["joined_at_ms"]),
            ("managed", "code", 5),
        )
        self.assertEqual(
            await self.ledger(),
            [(STUDENT, "system", "management_started", "code", None)],
        )
        # Starting management gives back anything graduation took.
        self.assertEqual(self.regained, [(ROOM, STUDENT)])

    async def test_a_failed_record_is_retried_once_then_reported(self):
        real, calls = self.store.start_managed, []

        async def flaky(*args: Any, **kw: Any) -> bool:
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("blip")
            return await real(*args, **kw)

        with patch.object(self.store, "start_managed", flaky):
            await self.on(member(STUDENT, "join", replaces="$code", ts=5))
        self.assertEqual(len(calls), 2)
        self.assertEqual((await self.ledger())[0][2], "management_started")

        async def broken(*args: Any, **kw: Any) -> bool:
            raise RuntimeError("down")

        target = "synapse_pangea_chat.student_invitations.protected.report_failure"
        with patch.object(self.store, "start_managed", broken), patch(target) as report:
            await self.on(member(OTHER, "join", replaces="$code"))
        report.assert_called_once()

    async def test_not_protected_admins_claims_and_instructors_are_not_managed(self):
        await self.on(member(STUDENT, "join", replaces="$code"), protected=False)
        await self.on(member(TEACHER, "join", replaces="$code"))
        for user, via in ((OTHER, "claim"), (THIRD, "instructor")):
            await self.on(member(user, "join", content={JOINED_VIA: via}))
        self.h.main.server_admins.add("@ops:x")
        await self.on(member("@ops:x", "join", replaces="$code"))
        self.assertEqual(await self.store.managed_in_room(ROOM), [])
        self.assertEqual(await self.ledger(), [])

    async def test_leave_removal_ban_and_rejoin_are_ledger_rows(self):
        self.events.add(
            member(STUDENT, "join", event_id="$j", replaces="$code"),
            member(STUDENT, "leave", event_id="$l"),
            member(STUDENT, "ban", event_id="$b", sender=TEACHER),
            member(STUDENT, "invite", event_id="$i", sender=TEACHER),
        )
        await self.on(member(STUDENT, "join", replaces="$code"))
        await self.on(member(STUDENT, "join", replaces="$j"))  # a profile change
        await self.on(member(STUDENT, "leave", replaces="$j"))
        await self.on(member(STUDENT, "join", replaces="$l", ts=LATER))
        await self.on(member(STUDENT, "leave", replaces="$j", sender=TEACHER))
        await self.on(member(STUDENT, "ban", replaces="$j", sender=TEACHER))
        await self.on(member(STUDENT, "leave", replaces="$b", sender=TEACHER))
        # Turning an invitation down is no leave of the course.
        await self.on(member(STUDENT, "leave", replaces="$i"))
        self.assertEqual(
            [(actor, action) for _, actor, action, _, _ in await self.ledger()],
            [
                ("system", "management_started"),
                (STUDENT, "left"),
                (STUDENT, "rejoined"),
                (TEACHER, "removed"),
                (TEACHER, "banned"),
            ],
        )
        record = await self.store.managed_record(STUDENT, ROOM)
        assert record is not None
        self.assertEqual(record["status"], "managed")

    async def test_a_rejoin_by_claim_is_a_rejoin_but_a_first_claim_is_not(self):
        # The claim's own record is written after its join.
        await self.store.start_managed(
            ROOM, OTHER, actor="system", via="email", joined_at_ms=1, now_ms=50
        )
        await self.on(member(OTHER, "join", content={JOINED_VIA: "claim"}, ts=40))
        self.assertEqual(len(await self.ledger()), 1)
        await self.on(member(OTHER, "join", content={JOINED_VIA: "claim"}, ts=60))
        self.assertEqual((await self.ledger())[-1][2], "rejoined")

    async def test_a_code_join_that_claims_an_invitation_starts_management_once(self):
        """Both callbacks see the join, the claim first, as registered."""
        await self.h.add(INVITED)
        self.h.verify(STUDENT, INVITED_KEY)
        join = member(STUDENT, "join", replaces="$code", ts=5)
        self.h.main.membership[(ROOM, STUDENT)] = "join"
        claiming = MembershipRelease(self.h.api, self.store, self.h.claims)
        await claiming.on_new_event(join, state(True))
        await self.on(join)
        self.assertEqual(
            await self.ledger(),
            [(STUDENT, "system", "management_started", "email", None)],
        )

    async def test_an_instructor_who_accepts_an_invitation_is_not_claimed_as_a_student(
        self,
    ):
        """An admin code marks the invitation and makes them an admin in a
        later write: a join accepted before it carries no mark of its own."""
        (inv,) = await self.h.add(INVITED)
        self.h.verify(STUDENT, INVITED_KEY)
        self.events.add(
            member(STUDENT, "invite", event_id="$i", content={JOINED_VIA: "instructor"})
        )
        self.h.main.membership[(ROOM, STUDENT)] = "join"
        claiming = MembershipRelease(self.h.api, self.store, self.h.claims)
        await claiming.on_new_event(
            member(STUDENT, "join", replaces="$i"), state(False)
        )
        self.assertEqual((await self.h.row(inv["invitation_id"]))["state"], "invited")
        self.assertIsNone(await self.store.managed_record(STUDENT, ROOM))

    async def test_an_unmanaged_member_leaving_writes_nothing(self):
        self.events.add(member(OTHER, "join", event_id="$oj"))
        await self.on(member(OTHER, "leave", replaces="$oj"))
        self.assertEqual(await self.ledger(), [])


class TestManagingExistingMembers(_Base):
    """A course made Protected at 100 by the teacher manages the members it
    has, and their app tells them once (managed-accounts doc)."""

    async def manage(self, *members: Any, now_ms: int = 110) -> List[str]:
        return await self.store.manage_present(ROOM, members, TEACHER, 100, now_ms)

    async def status(self, user_id: str) -> Tuple[str, Optional[str]]:
        record = await self.store.managed_record(user_id, ROOM)
        assert record is not None
        return record["status"], record["joined_via"]

    async def untold(self, user_id: str) -> List[str]:
        return [c["protected_by"] for c in await self.store.untold_courses(user_id)]

    async def test_each_is_managed_at_once_and_once(self) -> None:
        members = [(STUDENT, "code", 3), (OTHER, "unknown", 4)]
        self.assertEqual(await self.manage(*members), [STUDENT, OTHER])
        self.assertEqual(await self.manage(*members, now_ms=120), [])
        self.assertEqual(await self.status(STUDENT), ("managed", "code"))
        self.assertEqual(
            await self.ledger(),
            [
                (STUDENT, TEACHER, "management_started", "code", None),
                (OTHER, TEACHER, "management_started", "unknown", None),
            ],
        )

    async def test_the_student_is_told_once(self) -> None:
        await self.manage((STUDENT, "code", 3))
        self.assertEqual(
            await self.store.untold_courses(STUDENT),
            [{"room_id": ROOM, "protected_by": TEACHER}],
        )
        self.assertTrue(await self.store.tell_protected(STUDENT, ROOM, 130))
        self.assertTrue(await self.store.tell_protected(STUDENT, ROOM, 131))
        self.assertEqual(await self.untold(STUDENT), [])
        self.assertFalse(await self.store.tell_protected(OTHER, ROOM, 130))
        # A later change of the course tells nobody again.
        await self.manage((STUDENT, "code", 3), now_ms=140)
        self.assertEqual(await self.untold(STUDENT), [])

    async def test_one_managed_by_an_earlier_claim_is_told_too(self) -> None:
        # In a course not Protected a claim's record controlled nothing.
        await self.store.start_managed(
            ROOM, STUDENT, actor="system", via="email", joined_at_ms=1, now_ms=5
        )
        self.assertEqual(await self.manage((STUDENT, "claim", 1)), [STUDENT])
        self.assertEqual(await self.status(STUDENT), ("managed", "email"))
        self.assertEqual(await self.untold(STUDENT), [TEACHER])

    async def test_one_who_joined_a_protected_course_is_told_nothing(self) -> None:
        # Managed by the join hook; and one whose hook failed.
        await self.store.start_managed(
            ROOM, OTHER, actor="system", via="code", joined_at_ms=101, now_ms=102
        )
        self.assertEqual(
            await self.manage((OTHER, "code", 101), (THIRD, "code", 101)), [THIRD]
        )
        for user_id in (OTHER, THIRD):
            self.assertEqual(await self.status(user_id), ("managed", "code"))
            self.assertEqual(await self.untold(user_id), [])
            self.assertFalse(await self.store.tell_protected(user_id, ROOM, 130))

    async def test_records_of_an_earlier_builds_question_become_managed(self) -> None:
        await asked_before(self.store, STUDENT)
        await asked_before(self.store, OTHER, status="declined")
        members = [(STUDENT, "invite", 3), (OTHER, "invite", 3)]
        self.assertEqual(await self.manage(*members), [STUDENT, OTHER])
        for user_id in (STUDENT, OTHER):
            self.assertEqual(await self.status(user_id), ("managed", "invite"))
            self.assertEqual(await self.untold(user_id), [TEACHER])

    async def test_a_graduate_stays_graduated_and_is_told_nothing(self) -> None:
        await self.manage((STUDENT, "code", 3))
        await self.store.graduate(ROOM, [STUDENT], TEACHER, 120)
        self.assertEqual(await self.untold(STUDENT), [])
        self.assertEqual(await self.manage((STUDENT, "code", 3), now_ms=130), [])
        self.assertEqual((await self.status(STUDENT))[0], "graduated")
        # Joining again is joining a Protected course: no notice.
        await self.store.start_managed(
            ROOM, STUDENT, actor="system", via="code", joined_at_ms=140, now_ms=141
        )
        self.assertEqual(await self.untold(STUDENT), [])

    async def test_sign_in_and_power_level_repairs_never_overrule_a_graduation(self):
        (inv,) = await self.h.add(INVITED)
        self.h.verify(STUDENT, INVITED_KEY)
        await self.h.handlers.open(STUDENT, inv["invitation_id"])
        await self.store.graduate(ROOM, [STUDENT], TEACHER, 1)
        await self.h.claims.repair_managed_for(STUDENT)
        await self.h.claims.apply_managed_rule_in_room(ROOM)
        self.assertEqual((await self.status(STUDENT))[0], "graduated")

    async def test_one_asked_before_who_joins_again_is_managed_by_that_join(self):
        await asked_before(self.store, STUDENT)
        self.assertTrue(
            await self.store.start_managed(
                ROOM, STUDENT, actor="system", via="code", joined_at_ms=140, now_ms=141
            )
        )
        self.assertEqual(await self.status(STUDENT), ("managed", "code"))
        self.assertEqual(await self.untold(STUDENT), [])


class TestAClaimAsksNoOne(_Base):
    """A Protected course's invited student is claimed and managed without
    being asked, whether their account is new or older than the invitation
    (managed-accounts doc, #513)."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.h.admins.protected.add(ROOM)

        async def get_user_by_id(user_id: str) -> Any:
            return SimpleNamespace(creation_ts=1)  # older than any invitation

        self.h.main.get_user_by_id = get_user_by_id
        self.h.verify(STUDENT, INVITED_KEY)

    async def managed(self, user_id: str) -> Optional[Tuple[str, str]]:
        record = await self.store.managed_record(user_id, ROOM)
        if record is None:
            return None
        return record["status"], record["joined_via"]

    async def test_sign_in_claims_and_manages_an_existing_account(self):
        (inv,) = await self.h.add(INVITED)
        await self.h.claims.claim_matching_for(STUDENT)
        row = await self.h.row(inv["invitation_id"])
        self.assertEqual((row["state"], row["claimant"]), ("joined", STUDENT))
        self.assertEqual(self.h.joiner.joins, [(ROOM, STUDENT)])
        self.assertEqual(await self.managed(STUDENT), ("managed", "email"))
        self.assertEqual(
            [r[2] for r in await self.ledger()],
            ["management_started"],
        )

    async def test_opening_the_link_claims_and_manages_an_existing_account(self):
        (inv,) = await self.h.add(INVITED)
        status, body = await self.h.handlers.open(STUDENT, inv["invitation_id"])
        self.assertEqual((status, body["result"]), (200, "claimed"))
        self.assertEqual(await self.managed(STUDENT), ("managed", "email"))

    async def test_another_address_records_its_request_at_once(self):
        (inv,) = await self.h.add("someone@else.example")
        ident = inv["invitation_id"]
        status, body = await self.h.handlers.open(STUDENT, ident)
        self.assertEqual((status, body["result"]), (200, "pending"))
        self.assertIsNotNone(await self.store.get_request(ident, STUDENT))
        self.assertIsNone(await self.managed(STUDENT))
        # The educator's grant manages it, with nothing left to answer.
        outcome, _ = await self.h.approvals.grant(ident, STUDENT, TEACHER)
        self.assertEqual(outcome, "claimed")
        self.assertEqual(await self.managed(STUDENT), ("managed", "grant"))

    async def test_a_course_admin_or_a_server_admin_is_still_not_managed(self):
        self.h.admins.admins.add((ROOM, STUDENT))
        self.h.verify(THIRD, "third@school.example")
        self.h.main.server_admins.add(THIRD)
        await self.h.add(INVITED, "third@school.example")
        for user_id in (STUDENT, THIRD):
            await self.h.claims.claim_matching_for(user_id)
            self.assertIn((ROOM, user_id), self.h.joiner.joins)
            self.assertIsNone(await self.managed(user_id), user_id)

    async def test_a_claim_in_a_course_that_is_not_protected_gives_nothing_back(
        self,
    ):
        self.h.admins.protected.clear()
        regained: List[Tuple[str, str]] = []
        self.h.claims.regained = lambda room, user: regained.append((room, user))
        (inv,) = await self.h.add(INVITED)
        await self.h.claims.claim_matching_for(STUDENT)
        self.assertEqual((await self.h.row(inv["invitation_id"]))["state"], "joined")
        self.assertEqual(regained, [])

    async def test_a_claim_gives_back_what_graduation_took(self) -> None:
        regained: List[Tuple[str, str]] = []
        self.h.claims.regained = lambda room, user: regained.append((room, user))
        (inv,) = await self.h.add("someone@else.example")
        outcome, _ = await self.h.claims.claim(inv["invitation_id"], STUDENT)
        self.assertEqual((outcome, regained), ("not_eligible", []))
        await self.store.start_managed(
            ROOM, STUDENT, actor="system", via="code", joined_at_ms=1, now_ms=1
        )
        await self.store.graduate(ROOM, [STUDENT], TEACHER, 2)
        await self.h.add(INVITED)
        await self.h.claims.claim_matching_for(STUDENT)
        record = await self.store.managed_record(STUDENT, ROOM)
        assert record is not None
        self.assertEqual(record["status"], "managed")
        self.assertEqual(regained, [(ROOM, STUDENT)])

    async def test_the_students_own_canvas_identity_claims(self):
        identity = ("https://canvas.example", "ctx", "u1")
        await self.store.import_canvas(
            ROOM,
            *identity[:2],
            [("u1", "c@x.example", "c@x.example")],
            TEACHER,
            LATER,
            lambda: "canvas-row",
        )
        outcome, _ = await self.h.claims.claim(
            "canvas-row", STUDENT, canvas_identity=identity
        )
        self.assertEqual(outcome, "claimed")


class FakeApi:
    """The ModuleApi surface the course management route uses."""

    def __init__(self, h: Harness) -> None:
        self._hs = h.api._hs
        self.sent: List[Tuple[Dict[str, Any], bool]] = []
        self.unlisted: List[str] = []
        self.jobs: List[Any] = []
        self.joins_before_flag = False
        # Those ``main.get_event`` reads (``EventsMain``).
        self.events: Dict[str, Any] = h.main.get_event.__self__.events
        self.room_state: Dict[Tuple[str, str], Any] = {
            ("m.room.join_rules", ""): event(
                "m.room.join_rules", {"join_rule": "public", "access_code": "c1"}
            ),
            ("pangea.course_settings", ""): event(
                "pangea.course_settings",
                {"require_analytics_access": False, "central": True},
            ),
            ("m.room.member", TEACHER): member(TEACHER, "join"),
            ("m.room.member", STUDENT): member(STUDENT, "join", ts=3),
            ("m.room.member", OTHER): member(OTHER, "leave"),
        }
        self.public_room_list_manager = SimpleNamespace(
            remove_room_from_public_room_list=self._unlist
        )

    def run_as_background_process(self, desc: str, func: Any, *args: Any) -> None:
        """Held until ``background`` runs it, as after the reply."""
        self.jobs.append(func(*args))

    async def background(self) -> None:
        while self.jobs:
            await self.jobs.pop(0)

    async def _unlist(self, room_id: str) -> None:
        self.unlisted.append(room_id)

    async def get_room_state(self, room_id: str, event_filter: Any) -> Dict:
        types = {t for t, _ in event_filter}
        return {k: v for k, v in self.room_state.items() if k[0] in types}

    async def create_and_send_event_into_room(self, d: Dict[str, Any]) -> Any:
        from synapse_pangea_chat.joined_via import is_module_write

        if d["type"] == COURSE_MANAGEMENT and self.joins_before_flag:
            # Joined just before the flag: no hook managed them.
            self.room_state[("m.room.member", THIRD)] = member(THIRD, "join")
        self.sent.append((d, is_module_write()))
        key = (d["type"], d["state_key"])
        event_id = f"$sent{len(self.sent)}"
        prior = self.room_state.get(key)
        self.room_state[key] = self.events[event_id] = event(
            d["type"],
            d["content"],
            sender=d["sender"],
            event_id=event_id,
            replaces=prior.event_id if prior is not None else None,
        )
        return None


class TestCourseManagementRoute(_Base):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.fake = FakeApi(self.h)
        self.controls = FakeControls()
        # (course, student) for each share asked for.
        self.shared: List[Tuple[str, str]] = []
        # In the course, as its state above says.
        self.h.main.membership[(ROOM, STUDENT)] = "join"

    def handlers(self, verified: Any) -> ProtectedCourseHandlers:
        """``verified``: True or False for every caller, or an exception the
        verified-educator check raises."""
        self.asked_verified: List[str] = []

        async def is_verified(user_id: str) -> bool:
            self.asked_verified.append(user_id)
            if isinstance(verified, BaseException):
                raise verified
            return bool(verified)

        return ProtectedCourseHandlers(
            self.fake,
            self.store,
            self.h.admins,
            self.h.accounts,
            self.h.claims.unmanaged,
            is_verified,
            cast(Controls, self.controls),
            cast(Any, None),
            lambda room, *users: self.shared.extend((room, user) for user in users),
        )

    async def test_only_a_verified_educator_makes_a_course_protected(self):
        status, body = await self.handlers(False).set(
            TEACHER, {"room_id": ROOM, "protected": True}
        )
        self.assertEqual(
            (status, body["errcode"]), (403, "ORG.PANGEA.NOT_VERIFIED_EDUCATOR")
        )
        self.assertEqual(self.asked_verified, [TEACHER])
        self.assertEqual((self.fake.sent, self.fake.unlisted), ([], []))
        # A CMS that cannot answer is not a no: the teacher is told to retry,
        # and nothing is written.
        with patch.object(protected_api, "report_failure") as report:
            status, body = await self.handlers(
                VerificationUnavailable("CMS answered 500")
            ).set(TEACHER, {"room_id": ROOM, "protected": True})
        self.assertEqual(
            (status, body["errcode"]), (503, "ORG.PANGEA.VERIFICATION_UNAVAILABLE")
        )
        report.assert_called_once()
        self.assertEqual((self.fake.sent, self.fake.unlisted), ([], []))
        status, _ = await self.handlers(True).set(
            STUDENT, {"room_id": ROOM, "protected": True}
        )
        self.assertEqual(status, 403)

    async def test_the_app_asks_whether_the_caller_is_verified(self):
        self.assertEqual(
            await self.handlers(True).verified(TEACHER), (200, {"verified": True})
        )
        self.assertEqual(self.asked_verified, [TEACHER])
        self.assertEqual(
            await self.handlers(False).verified(STUDENT), (200, {"verified": False})
        )
        with patch.object(protected_api, "report_failure") as report:
            status, body = await self.handlers(
                VerificationUnavailable("down")
            ).verified(TEACHER)
        self.assertEqual(
            (status, body["errcode"]), (503, "ORG.PANGEA.VERIFICATION_UNAVAILABLE")
        )
        report.assert_called_once()

    async def test_a_protected_course_keeps_working_without_asking_again(self):
        # Only turning a course Protected is gated: its controls change for
        # an admin whatever the check would answer now.
        self.assertEqual(
            (
                await self.handlers(True).set(
                    TEACHER, {"room_id": ROOM, "protected": True}
                )
            )[0],
            200,
        )
        h = self.handlers(VerificationUnavailable("down"))
        status, _ = await h.set(TEACHER, {"room_id": ROOM, "outside": {"dms": True}})
        self.assertEqual((status, self.asked_verified), (200, []))

    async def test_private_then_knock_then_the_flag_then_members_are_managed(self):
        h = self.handlers(True)
        status, body = await h.set(
            TEACHER, {"room_id": ROOM, "protected": True, "outside": {"dms": True}}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["asked"], [STUDENT])
        self.assertEqual(self.fake.unlisted, [ROOM])
        (rules, _), (settings, _), (flag, flag_by_module) = self.fake.sent
        self.assertEqual(
            (rules["type"], rules["content"], rules["sender"]),
            ("m.room.join_rules", {"join_rule": "knock", "access_code": "c1"}, TEACHER),
        )
        # Analytics are shared on joining, over the course's other settings.
        self.assertEqual(
            (settings["type"], settings["content"], settings["sender"]),
            (
                "pangea.course_settings",
                {"require_analytics_access": True, "central": True},
                TEACHER,
            ),
        )
        self.assertEqual((flag["type"], flag_by_module), (COURSE_MANAGEMENT, True))
        self.assertEqual(management(flag["content"]), flag["content"])
        self.assertTrue(flag["content"]["outside"]["dms"])
        # No managed student yet: the course made Protected and the control
        # change are each one course-level row, naming who did it.
        self.assertEqual(
            await self.ledger(),
            [
                (None, TEACHER, "control_changed", None, "protected=on"),
                (None, TEACHER, "control_changed", None, "outside.dms=on"),
                (None, TEACHER, "control_changed", None, "outside.media=off"),
                (STUDENT, TEACHER, "management_started", "unknown", None),
            ],
        )
        # Each shares their analytics with the course.
        self.assertEqual(self.shared, [(ROOM, STUDENT)])
        # A control change with a managed student: still one course-level row,
        # and the student is not managed or told again.
        status, body = await h.set(
            TEACHER, {"room_id": ROOM, "in_course": {"calls": False}}
        )
        self.assertEqual((status, body["asked"]), (200, []))
        self.assertEqual(
            (await self.ledger())[-1],
            (None, TEACHER, "control_changed", None, "in_course.calls=off"),
        )
        self.assertEqual(len(self.fake.sent), 4)  # nor knock nor settings rewritten
        status, body = await h.set(TEACHER, {"room_id": ROOM, "protected": False})
        self.assertEqual((status, body["errcode"]), (409, "ORG.PANGEA.PROTECTED_STAYS"))
        status, _ = await h.set(TEACHER, {"room_id": ROOM, "outside": {"dms": "on"}})
        self.assertEqual(status, 400)

    async def test_a_course_made_protected_starts_with_outside_media_off(self):
        h = self.handlers(True)
        status, body = await h.set(TEACHER, {"room_id": ROOM, "protected": True})
        self.assertEqual(status, 200, body)
        written = self.fake.sent[-1][0]["content"]
        self.assertEqual(
            (written["outside"]["media"], written["in_course"]["media"]), (False, True)
        )
        self.assertNotIn("media", written)
        self.assertEqual(
            [r[4] for r in await self.ledger() if r[2] == "control_changed"],
            ["protected=on", "outside.media=off"],
        )
        # Teachers turn each on and off anytime; a malformed value is refused.
        status, body = await h.set(
            TEACHER, {"room_id": ROOM, "outside": {"media": True}}
        )
        self.assertEqual((status, body["management"]["outside"]["media"]), (200, True))
        self.assertEqual((await self.ledger())[-1][4], "outside.media=on")
        status, body = await h.set(
            TEACHER, {"room_id": ROOM, "in_course": {"media": False}}
        )
        self.assertEqual((await self.ledger())[-1][4], "in_course.media=off")
        status, _ = await h.set(TEACHER, {"room_id": ROOM, "outside": {"media": "on"}})
        self.assertEqual(status, 400)

    async def test_media_asked_for_with_protection_is_kept(self):
        status, body = await self.handlers(True).set(
            TEACHER,
            {
                "room_id": ROOM,
                "protected": True,
                "outside": {"media": True},
                "in_course": {"media": False},
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            (
                body["management"]["outside"]["media"],
                body["management"]["in_course"]["media"],
            ),
            (True, False),
        )

    async def test_an_already_protected_course_keeps_media_on(self):
        # Protected before the control existed: no key, so on, and another
        # control's change leaves it on.
        self.fake.room_state[(COURSE_MANAGEMENT, "")] = event(
            COURSE_MANAGEMENT, {"protected": True}
        )
        self.fake.room_state[("pangea.course_settings", "")] = event(
            "pangea.course_settings", {"require_analytics_access": True}
        )
        status, body = await self.handlers(True).set(
            TEACHER, {"room_id": ROOM, "outside": {"dms": True}}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            (
                body["management"]["outside"]["media"],
                body["management"]["in_course"]["media"],
            ),
            (True, True),
        )
        self.assertFalse([r for r in await self.ledger() if "media" in (r[4] or "")])

    async def test_members_are_managed_after_the_flag_so_no_join_is_missed(self):
        self.fake.joins_before_flag = True
        # Managed by the join hook once the flag is written: left alone.
        await self.store.start_managed(
            ROOM, OTHER, actor="system", via="code", joined_at_ms=1, now_ms=LATER
        )
        self.fake.room_state[("m.room.member", OTHER)] = member(OTHER, "join")
        status, body = await self.handlers(True).set(
            TEACHER, {"room_id": ROOM, "protected": True}
        )
        self.assertEqual((status, sorted(body["asked"])), (200, [STUDENT, THIRD]))
        record = await self.store.managed_record(OTHER, ROOM)
        assert record is not None
        self.assertEqual(record["status"], "managed")

    async def test_mine_tells_of_the_course_until_the_student_has_read_it(self):
        h = self.handlers(True)
        await h.set(TEACHER, {"room_id": ROOM, "protected": True})
        # Another admin's later change is not who made it Protected.
        self.h.admins.admins.add((ROOM, "@coteacher:x"))
        await h.set("@coteacher:x", {"room_id": ROOM, "outside": {"dms": True}})
        told = [{"room_id": ROOM, "protected_by": TEACHER}]
        self.assertEqual(await self.made_protected(h, STUDENT), told)
        self.assertEqual(await self.made_protected(h, OTHER), [])
        # Not while the course's controls do not apply: deleted, or its admin.
        self.controls.courses = []
        self.assertEqual(await self.made_protected(h, STUDENT), [])
        self.controls.courses = [{"room_id": ROOM, "admin": True}]
        self.assertEqual(await self.made_protected(h, STUDENT), [])
        self.controls.courses = [{"room_id": ROOM, "admin": False}]
        self.assertEqual(await self.made_protected(h, STUDENT), told)
        seen = {"room_id": ROOM}
        self.assertEqual(await h.protected_seen(STUDENT, seen), (200, {}))
        self.assertEqual(await self.made_protected(h, STUDENT), [])
        self.assertEqual((await h.protected_seen(OTHER, seen))[0], 404)
        self.assertEqual((await h.protected_seen(STUDENT, {}))[0], 400)

    async def made_protected(self, h: Any, user_id: str) -> List[Dict[str, Any]]:
        status, body = await h.mine(user_id)
        self.assertEqual(status, 200)
        return cast(List[Dict[str, Any]], body["made_protected"])

    async def test_only_a_course_admin_reads_the_members(self):
        h = self.handlers(True)
        await h.set(TEACHER, {"room_id": ROOM, "protected": True})
        status, body = await h.members(TEACHER, {"room_id": ROOM})
        self.assertEqual(
            [(m["user_id"], m["status"]) for m in body["members"]],
            [(STUDENT, "managed")],
        )
        self.assertEqual((await h.members(STUDENT, {"room_id": ROOM}))[0], 403)


class TestLeftUnseenRoute(_Base):
    """``course_management/left_unseen``: the students whose newest ledger row
    after ``since_ms`` is ``left``, and that newest row's time, for the
    dashboard's count of students who left since an admin last looked."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.fake = FakeApi(self.h)

        async def not_verified(_user_id: str) -> bool:
            return False

        self.p = ProtectedCourseHandlers(
            self.fake,
            self.store,
            self.h.admins,
            self.h.accounts,
            self.h.claims.unmanaged,
            not_verified,
            cast(Controls, FakeControls()),
            cast(Any, None),
        )

    async def rows(self, *rows: Tuple[Optional[str], str, int]) -> None:
        from synapse_pangea_chat.student_invitations.managed_events import (
            record_managed_event,
        )

        def write(txn: Any) -> None:
            for user_id, action, ts in rows:
                record_managed_event(
                    txn,
                    room_id=ROOM,
                    user_id=user_id,
                    actor=TEACHER if user_id is None else user_id,
                    action=action,
                    via=None if user_id is None else "code",
                    now_ms=ts,
                )

        await self.store.ensure()
        await self.store.db.runInteraction("test_rows", write)

    async def test_counts_each_student_whose_newest_row_since_is_left(self):
        await self.rows(
            # Came back since: not waiting on the admin.
            (STUDENT, "left", 110),
            (STUDENT, "rejoined", 120),
            # Left since, twice: once.
            (OTHER, "left", 95),
            (OTHER, "left", 130),
            # Left before the mark only.
            (THIRD, "left", 90),
            ("@d:x", "management_started", 101),
            ("@d:x", "left", 140),
            # Graduated after leaving; removed and banned are not leaving.
            ("@g:x", "left", 145),
            ("@g:x", "graduated", 150),
            ("@r:x", "removed", 160),
            ("@b:x", "banned", 165),
            (None, "control_changed", 170),
        )
        self.assertEqual(
            await self.p.left_unseen(TEACHER, {"room_id": ROOM, "since_ms": "100"}),
            (200, {"count": 2, "newest_ts_ms": 170}),
        )
        # Only rows after the mark: at 140 only @d's leave is at it, so none.
        self.assertEqual(
            await self.p.left_unseen(TEACHER, {"room_id": ROOM, "since_ms": "140"}),
            (200, {"count": 0, "newest_ts_ms": 170}),
        )
        self.assertEqual(
            await self.p.left_unseen(TEACHER, {"room_id": ROOM, "since_ms": "170"}),
            (200, {"count": 0, "newest_ts_ms": None}),
        )

    async def test_only_a_course_admin_and_a_time_since(self):
        self.assertEqual(
            (await self.p.left_unseen(STUDENT, {"room_id": ROOM, "since_ms": "0"}))[0],
            403,
        )
        for query in (
            {"room_id": ROOM},
            {"room_id": ROOM, "since_ms": "-1"},
            {"room_id": ROOM, "since_ms": "1" * 16},
            {"room_id": "nope", "since_ms": "0"},
        ):
            with self.subTest(query=query):
                status, _ = await self.p.left_unseen(TEACHER, query)
                self.assertEqual(status, 400)


class FakeControls:
    def __init__(self) -> None:
        self.courses: List[Dict[str, Any]] = [{"room_id": ROOM, "admin": False}]

    async def status(self, user_id: str) -> Dict[str, Any]:
        return {"user": user_id, "courses": self.courses}


if __name__ == "__main__":
    unittest.main()


class TestLedgerMigrationOnSqlite(unittest.TestCase):
    """The ledger as first built named a student and a join method on every
    row; a control change's course-level row has neither. SQLite (the local
    stack's database) cannot drop NOT NULL in place, so the table is rebuilt
    once, keeping its rows; ``test_seat_invitations_e2e`` covers Postgres."""

    def test_the_ledger_takes_a_course_level_row_and_keeps_its_rows(self) -> None:
        import sqlite3

        from synapse_pangea_chat.student_invitations.store import SCHEMA, migrate

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute(
            "CREATE TABLE pangea_managed_account_event (event_id TEXT PRIMARY KEY,"
            " room_id TEXT NOT NULL, user_id TEXT NOT NULL, actor TEXT NOT NULL,"
            " action TEXT NOT NULL, via TEXT NOT NULL, ts_ms BIGINT NOT NULL)"
        )
        db.execute(
            "INSERT INTO pangea_managed_account_event VALUES"
            " ('e1', 'r', 'u', 't', 'left', 'code', 5)"
        )
        for sql in SCHEMA:
            db.execute(sql)

        class Txn:
            def __init__(self) -> None:
                self.cursor = db.cursor()

            def execute(self, sql: str, args: Any = ()) -> None:
                self.cursor.execute(sql, args)

            def fetchall(self) -> List[Any]:
                return self.cursor.fetchall()

        migrate(Txn())
        migrate(Txn())
        db.execute(
            "INSERT INTO pangea_managed_account_event VALUES"
            " ('e2', 'r', NULL, 't', 'control_changed', NULL, 6, 'outside.dms=on')"
        )
        self.assertEqual(
            db.execute(
                "SELECT * FROM pangea_managed_account_event ORDER BY event_id"
            ).fetchall(),
            [
                ("e1", "r", "u", "t", "left", "code", 5, None),
                ("e2", "r", None, "t", "control_changed", None, 6, "outside.dms=on"),
            ],
        )
        self.assertIn(
            "pangea_managed_account_event_room",
            [
                r[1]
                for r in db.execute("PRAGMA index_list(pangea_managed_account_event)")
            ],
        )


class TestCourseLevelRowRule(unittest.TestCase):
    """A control change has no student and no join method; every other row has
    both. A row with only one of them is refused before any write."""

    def test_only_a_control_change_is_course_level_and_never_half_so(self) -> None:
        from synapse_pangea_chat.student_invitations.managed_events import (
            record_managed_event,
        )

        class Txn:
            def __init__(self) -> None:
                self.writes = 0

            def execute(self, sql: str, args: Any = ()) -> None:
                self.writes += 1

        refused = [
            ("left", None, "code"),
            ("left", "@s:x", None),
            ("left", None, None),
            ("control_changed", "@s:x", "code"),
            ("control_changed", None, "code"),
            ("control_changed", "@s:x", None),
        ]
        for action, user_id, via in refused:
            txn = Txn()
            with self.subTest(action=action, user_id=user_id, via=via):
                with self.assertRaises(ValueError):
                    record_managed_event(
                        txn,
                        room_id=ROOM,
                        user_id=user_id,
                        actor=TEACHER,
                        action=action,
                        via=via,
                        now_ms=1,
                    )
                self.assertEqual(txn.writes, 0)
        for action, user_id, via in [
            ("left", "@s:x", "code"),
            ("control_changed", None, None),
        ]:
            txn = Txn()
            record_managed_event(
                txn,
                room_id=ROOM,
                user_id=user_id,
                actor=TEACHER,
                action=action,
                via=via,
                now_ms=1,
            )
            self.assertEqual(txn.writes, 1)
