"""Suspending a managed student's account (pangeachat/.github#1054): who may
suspend or reinstate whom, the ledger rows, the native Synapse flag, the
reads, and graduation from the last managing course ending it.

Over the real store on an in-memory database; Synapse's suspension flag and
the controls' read of managing courses are doubles.
"""

from __future__ import annotations

from typing import Any, Dict, List, Set, cast
from unittest.mock import patch

from synapse_pangea_chat.student_invitations import suspension as suspension_module
from synapse_pangea_chat.student_invitations.controls import Controls, Managing
from synapse_pangea_chat.student_invitations.suspension import (
    Suspensions,
    check_native_suspension,
)
from tests.test_protected_courses_unit import _Base
from tests.test_seat_invitations_unit import (
    OTHER,
    OTHER_ROOM,
    ROOM,
    STUDENT,
    TEACHER,
    THIRD,
)

OTHER_TEACHER = "@other-teacher:x"


class NativeFlag:
    """Synapse's ``users.suspended``, on the harness's main store."""

    def __init__(self, main: Any) -> None:
        self.suspended: Set[str] = set()
        self.fail_set = False
        main.get_user_suspended_status = self.get
        main.set_user_suspended_status = self.set

    async def get(self, user_id: str) -> bool:
        return user_id in self.suspended

    async def set(self, user_id: str, suspended: bool) -> None:
        if self.fail_set:
            raise RuntimeError("database down")
        if suspended:
            self.suspended.add(user_id)
        else:
            self.suspended.discard(user_id)


class ManagingFromStore:
    """``Controls.managing`` over the real records: a record manages only in
    a Protected course, and says whether the student is its admin."""

    def __init__(self, store: Any, admins: Any) -> None:
        self._store = store
        self._admins = admins

    async def managing(self, user_ids: Any) -> Dict[str, List[Managing]]:
        rows = await self._store.managing_courses(sorted(set(user_ids)))
        result: Dict[str, List[Managing]] = {}
        for user_id, room_ids in rows.items():
            for room_id in room_ids:
                if room_id not in self._admins.protected:
                    continue
                result.setdefault(user_id, []).append(
                    Managing(
                        room_id,
                        {},
                        await self._admins.is_course_admin(room_id, user_id),
                    )
                )
        return result


class _SuspensionBase(_Base):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.native = NativeFlag(self.h.main)
        self.h.admins.protected = {ROOM, OTHER_ROOM}
        self.h.admins.admins.add((OTHER_ROOM, OTHER_TEACHER))
        self.s = Suspensions(
            self.h.api,
            self.store,
            self.h.admins,
            cast(Controls, ManagingFromStore(self.store, self.h.admins)),
        )
        await self.manage(ROOM, STUDENT)

    async def manage(self, room_id: str, user_id: str) -> None:
        await self.store.start_managed(
            room_id, user_id, actor=user_id, via="code", joined_at_ms=1, now_ms=1
        )

    async def suspend(
        self, caller: str, user_id: str = STUDENT, room_id: str = ROOM
    ) -> Any:
        return await self.s.set(
            caller, {"room_id": room_id, "user_id": user_id, "suspended": True}
        )

    async def reinstate(
        self, caller: str, user_id: str = STUDENT, room_id: str = ROOM
    ) -> Any:
        return await self.s.set(
            caller, {"room_id": room_id, "user_id": user_id, "suspended": False}
        )

    async def actions(self, room_id: str = ROOM) -> List[Any]:
        rows = await self.h.managed_events(room_id)
        return [
            (e["user_id"], e["actor"], e["action"], e["detail"])
            for e in reversed(rows)
            if e["action"] in ("suspended", "reinstated")
        ]


class TestWhoMaySuspendWhom(_SuspensionBase):
    async def test_a_course_admin_suspends_and_reinstates_their_managed_student(
        self,
    ):
        self.assertEqual(
            await self.suspend(TEACHER),
            (200, {"user_id": STUDENT, "suspended": True}),
        )
        self.assertEqual(self.native.suspended, {STUDENT})
        self.assertEqual(
            await self.reinstate(TEACHER),
            (200, {"user_id": STUDENT, "suspended": False}),
        )
        self.assertEqual(self.native.suspended, set())
        self.assertEqual(
            await self.actions(),
            [
                (STUDENT, TEACHER, "suspended", None),
                (STUDENT, TEACHER, "reinstated", None),
            ],
        )

    async def test_someone_who_is_not_the_courses_admin_is_refused(self):
        for caller in (STUDENT, OTHER, OTHER_TEACHER):
            with self.subTest(caller=caller):
                status, body = await self.suspend(caller)
                self.assertEqual((status, body["errcode"]), (403, "M_FORBIDDEN"))
        self.assertEqual(self.native.suspended, set())
        self.assertEqual(await self.actions(), [])

    async def test_a_course_that_is_not_protected_cannot_suspend(self):
        self.h.admins.protected = {OTHER_ROOM}
        status, body = await self.suspend(TEACHER)
        self.assertEqual((status, body["errcode"]), (409, "ORG.PANGEA.NOT_PROTECTED"))
        self.assertEqual(self.native.suspended, set())

    async def test_a_student_this_course_does_not_manage_is_refused(self):
        # Not managed anywhere; managed only by another course; once managed
        # here but graduated; and only asked here.
        await self.manage(OTHER_ROOM, OTHER)
        await self.manage(ROOM, THIRD)
        await self.store.graduate(ROOM, [THIRD], TEACHER, 5)
        await self.store.ask(ROOM, [("@asked:x", "code", 1)], TEACHER, 5, 0)
        for user_id in ("@nobody:x", OTHER, THIRD, "@asked:x"):
            with self.subTest(user_id=user_id):
                status, body = await self.suspend(TEACHER, user_id)
                self.assertEqual((status, body["errcode"]), (404, "M_NOT_FOUND"))
        self.assertEqual(self.native.suspended, set())
        self.assertEqual(await self.actions(), [])

    async def test_a_managed_student_made_the_courses_admin_is_refused(self):
        self.h.admins.admins.add((ROOM, STUDENT))
        status, _ = await self.suspend(TEACHER)
        self.assertEqual(status, 404)
        self.assertEqual(self.native.suspended, set())

    async def test_an_admin_of_any_managing_course_reinstates(self):
        await self.manage(OTHER_ROOM, STUDENT)
        await self.suspend(TEACHER)
        # The other course's admin cannot reinstate through a course they do
        # not admin, but can through their own.
        status, _ = await self.reinstate(OTHER_TEACHER, room_id=ROOM)
        self.assertEqual(status, 403)
        self.assertEqual(self.native.suspended, {STUDENT})
        status, body = await self.reinstate(OTHER_TEACHER, room_id=OTHER_ROOM)
        self.assertEqual((status, body["suspended"]), (200, False))
        self.assertEqual(self.native.suspended, set())
        self.assertEqual(
            await self.actions(OTHER_ROOM),
            [(STUDENT, OTHER_TEACHER, "reinstated", None)],
        )

    async def test_a_suspension_the_team_made_is_not_the_courses_to_change(self):
        # Suspended by a server admin through Synapse's own admin API: no
        # course record, so a course admin neither takes it over nor lifts it.
        self.native.suspended.add(STUDENT)
        status, body = await self.suspend(TEACHER)
        self.assertEqual(
            (status, body["errcode"]), (409, "ORG.PANGEA.SUSPENDED_BY_PANGEA")
        )
        status, body = await self.reinstate(TEACHER)
        self.assertEqual(
            (status, body["errcode"]), (409, "ORG.PANGEA.SUSPENDED_BY_PANGEA")
        )
        self.assertEqual(self.native.suspended, {STUDENT})
        self.assertEqual(await self.actions(), [])

    async def test_repeats_are_safe_and_write_one_row_each(self):
        await self.suspend(TEACHER)
        self.assertEqual((await self.suspend(TEACHER))[0], 200)
        await self.reinstate(TEACHER)
        self.assertEqual(
            await self.reinstate(TEACHER),
            (200, {"user_id": STUDENT, "suspended": False}),
        )
        self.assertEqual(
            [a for _, _, a, _ in await self.actions()], ["suspended", "reinstated"]
        )

    async def test_a_failed_flag_write_is_finished_by_a_retry(self):
        self.native.fail_set = True
        with patch.object(suspension_module, "report_failure") as report:
            status, body = await self.suspend(TEACHER)
        self.assertEqual(status, 503)
        self.assertEqual(body["errcode"], "ORG.PANGEA.SUSPENSION_UNAVAILABLE")
        report.assert_called_once()
        self.native.fail_set = False
        self.assertEqual((await self.suspend(TEACHER))[0], 200)
        self.assertEqual(self.native.suspended, {STUDENT})
        # Reinstating: the flag is lifted before the record goes, so a failed
        # lift keeps the record and a retry finishes it.
        self.native.fail_set = True
        with patch.object(suspension_module, "report_failure"):
            self.assertEqual((await self.reinstate(TEACHER))[0], 503)
        self.assertEqual(self.native.suspended, {STUDENT})
        self.native.fail_set = False
        self.assertEqual((await self.reinstate(TEACHER))[0], 200)
        self.assertEqual(self.native.suspended, set())
        self.assertEqual(
            [a for _, _, a, _ in await self.actions()], ["suspended", "reinstated"]
        )

    async def test_a_malformed_body_is_refused(self):
        for body in (
            {"room_id": ROOM, "user_id": STUDENT},
            {"room_id": ROOM, "user_id": STUDENT, "suspended": "yes"},
            {"room_id": ROOM, "suspended": True},
            {"room_id": ROOM, "user_id": "student", "suspended": True},
            {"room_id": "nope", "user_id": STUDENT, "suspended": True},
            [],
        ):
            with self.subTest(body=body):
                status, _ = await self.s.set(TEACHER, body)
                self.assertEqual(status, 400)


class TestReads(_SuspensionBase):
    async def test_the_student_reads_whether_they_are_suspended_and_by_whom(self):
        self.assertEqual(
            await self.s.mine(STUDENT), (200, {"suspended": False, "room_id": None})
        )
        await self.suspend(TEACHER)
        self.assertEqual(
            await self.s.mine(STUDENT), (200, {"suspended": True, "room_id": ROOM})
        )
        # The team's suspension is a suspension too, with no course to ask.
        self.native.suspended.add(OTHER)
        self.assertEqual(
            await self.s.mine(OTHER), (200, {"suspended": True, "room_id": None})
        )

    async def test_a_course_admin_reads_who_is_suspended(self):
        await self.manage(ROOM, OTHER)
        await self.suspend(TEACHER)
        self.assertEqual(await self.s.suspended([STUDENT, OTHER]), {STUDENT})


class TestGraduation(_SuspensionBase):
    async def test_graduating_from_the_last_managing_course_ends_it(self):
        await self.manage(OTHER_ROOM, STUDENT)
        await self.suspend(TEACHER)
        await self.store.graduate(ROOM, [STUDENT], TEACHER, 10)
        await self.s.after_graduation(ROOM, STUDENT)
        # Another course still manages them: still suspended.
        self.assertEqual(self.native.suspended, {STUDENT})
        await self.store.graduate(OTHER_ROOM, [STUDENT], OTHER_TEACHER, 20)
        await self.s.after_graduation(OTHER_ROOM, STUDENT)
        self.assertEqual(self.native.suspended, set())
        self.assertEqual(
            await self.actions(OTHER_ROOM),
            [(STUDENT, OTHER_TEACHER, "reinstated", "graduated")],
        )
        # Nothing left to end: a retry writes nothing.
        await self.s.after_graduation(OTHER_ROOM, STUDENT)
        self.assertEqual(len(await self.actions(OTHER_ROOM)), 1)

    async def test_graduation_leaves_the_teams_suspension(self):
        self.native.suspended.add(STUDENT)
        await self.store.graduate(ROOM, [STUDENT], TEACHER, 10)
        await self.s.after_graduation(ROOM, STUDENT)
        self.assertEqual(self.native.suspended, {STUDENT})


class TestStartupCheck(_SuspensionBase):
    def test_a_synapse_without_the_flag_stops_the_server(self):
        check_native_suspension(self.h.main)
        del self.h.main.set_user_suspended_status
        with self.assertRaises(RuntimeError):
            check_native_suspension(self.h.main)
