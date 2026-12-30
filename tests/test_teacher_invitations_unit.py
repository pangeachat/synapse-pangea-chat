"""A course admin's teacher invitations from the dashboard's Add teachers
(email_invite/teacher_invitations.py; knock-with-code.instructions.md, "Codes,
share kit and existing courses").

Runs the real invitation store, the real invitation sender and the real
provisioner over an in-memory database; Synapse's room state, the mailer and
the address's refusal records are stubbed.
"""

from __future__ import annotations

import itertools
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from synapse_pangea_chat.email_invite.course_invitation_api import CourseInvitationAPI
from synapse_pangea_chat.email_invite.teacher_invitations import (
    ALREADY_ADMIN,
    ALREADY_INVITED,
    TeacherInvitations,
    TeacherInvitationsResource,
)
from tests.test_instructor_invitations_unit import (
    EMAIL,
    OWNER,
    ROOM,
    TEACHER,
    _Base,
)

MODULE = "synapse_pangea_chat.email_invite.teacher_invitations"
DAY_MS = 24 * 60 * 60 * 1000
NOW = 1_000_000

_CODES = itertools.count(1)


async def _fresh_code(*_args):
    return f"t3chr{next(_CODES) % 100:02d}"


class _Admins:
    def __init__(self, admins: set[str]):
        self.admins = admins

    async def is_course_admin(self, room_id: str, user_id: str) -> bool:
        return room_id == ROOM and user_id in self.admins


class _Rooms:
    async def course_name(self, room_id: str):
        return "Spanish 101" if room_id == ROOM else None


class _TeacherBase(_Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.now = NOW
        main = self.api._hs.get_datastores.return_value.main
        self.bound: dict[str, str] = {}
        main.get_user_id_by_threepid = AsyncMock(
            side_effect=lambda medium, address: self.bound.get(address)
        )
        self.api.account_data_manager.get_global = AsyncMock(return_value=None)
        self.api.get_profile_for_user = AsyncMock(
            return_value=SimpleNamespace(display_name="Ana Owner")
        )
        self.mailer = MagicMock()
        self.mailer.send_course_reminder = AsyncMock()
        self.refusals = MagicMock()
        self.refusals.address_standing = AsyncMock(
            return_value=SimpleNamespace(refused=False, suppressed=False)
        )
        config = SimpleNamespace(app_base_url="https://app.example.test")
        sender = CourseInvitationAPI(
            self.api,
            config,
            self.claims,
            self.invitations,
            self.mailer,
            "reminder",
            contact_refusals=self.refusals,
        )
        self.admins = _Admins({OWNER})
        self.logic = TeacherInvitations(
            self.api,
            self.invitations,
            self.claims,
            sender,
            self.admins,
            _Rooms(),
            now=lambda: self.now,
        )
        patcher = patch(f"{MODULE}.new_unique_code", AsyncMock(side_effect=_fresh_code))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _invite(self, **body: Any):
        return await self.logic.invite(OWNER, {"room_id": ROOM, "email": EMAIL, **body})

    def _sent(self) -> list[dict]:
        return [call.kwargs for call in self.mailer.send_course_reminder.call_args_list]


class TestInvite(_TeacherBase):
    async def test_send_now_emails_the_claim_link_once(self):
        # The send is timed by the homeserver's clock, as every delivery is.
        self.api._hs.get_clock.return_value.time_msec.return_value = 4242
        status, view = await self._invite()
        self.assertEqual(status, 200, view)
        self.assertEqual(view["state"], "sent")
        self.assertEqual(view["email"], EMAIL)
        self.assertEqual(view["invited_by"], OWNER)
        self.assertIsNone(view["send_at_ms"])
        # When it went, for the dashboard's "Sent …".
        self.assertEqual(view["sent_at_ms"], 4242)
        [mail] = self._sent()
        self.assertEqual(mail["email_address"], EMAIL)
        self.assertIn("Spanish 101", mail["subject"])
        self.assertIn("Ana Owner", mail["body"])
        self.assertIn("does not use a seat", mail["body"])
        self.assertIn(f"?cinv={view['invitation_id']}", mail["claim_url"])
        self.assertIn(mail["claim_code"], mail["claim_url"])
        row = await self.invitations.get(view["invitation_id"])
        self.assertEqual(row["specification"]["kind"], "instructor")
        self.assertEqual(row["specification"]["source"], "dashboard")
        self.assertEqual(row["room_id"], ROOM)
        status_read = await self.invitations.status(view["invitation_id"])
        self.assertEqual(status_read["source"], "dashboard")
        self.assertEqual(status_read["delivery_outcome"], "accepted")

    async def test_a_claim_during_the_send_still_answers_the_whole_invitation(self):
        # The teacher opens the link the moment it lands, before the route
        # answers: the invitation has left the waiting list by then.
        async def land_and_leave(**kwargs: Any) -> None:
            await self.invitations.revoke_teacher_invitation(
                kwargs["claim_url"].split("cinv=")[1], ROOM
            )

        self.mailer.send_course_reminder.side_effect = land_and_leave
        status, view = await self._invite()
        self.assertEqual(status, 200, view)
        self.assertEqual(view["email"], EMAIL)
        self.assertEqual(view["invited_by"], OWNER)
        self.assertEqual(view["created_at_ms"], NOW)
        self.assertEqual(view["state"], "sent")

    async def test_only_a_course_admin_may_invite_list_or_withdraw(self):
        body = {"room_id": ROOM, "email": EMAIL}
        for call in (
            self.logic.invite(TEACHER, body),
            self.logic.list(TEACHER, {"room_id": ROOM}),
            self.logic.withdraw(TEACHER, {**body, "invitation_id": "x"}),
        ):
            status, answer = await call
            self.assertEqual(status, 403)
            self.assertEqual(answer["errcode"], "M_FORBIDDEN")
        self.assertEqual(self._sent(), [])

    async def test_bad_input_is_400(self):
        for body in (
            {"email": "not-an-address"},
            {"room_id": "course:x"},
            {"send_at_ms": NOW - 1},
            {"send_at_ms": NOW + 367 * DAY_MS},
            {"send_at_ms": True},
            {"send_at_ms": "tomorrow"},
        ):
            with self.subTest(body=body):
                status, _ = await self._invite(**body)
                self.assertEqual(status, 400)
        status, _ = await self.logic.invite(OWNER, ["not", "an", "object"])
        self.assertEqual(status, 400)
        self.assertEqual(self._sent(), [])

    async def test_a_waiting_address_is_not_invited_twice(self):
        await self._invite()
        status, answer = await self._invite(email=EMAIL.upper())
        self.assertEqual(status, 409)
        self.assertEqual(answer["errcode"], ALREADY_INVITED)
        self.assertEqual(len(self._sent()), 1)

    async def test_an_open_team_invitation_blocks_a_second_one(self):
        """The team's own invitation for the same course and address, waiting or
        being claimed, counts as already invited: two open invitations would
        send the teacher two links. One withdrawn, or into another course,
        does not."""
        for operator_key, room, email, revoke, blocked in (
            ("instructor:same", ROOM, EMAIL.title(), False, True),
            ("instructor:claiming", ROOM, EMAIL, False, True),
            ("instructor:other-room", "!other:x", EMAIL, False, False),
            ("instructor:withdrawn", ROOM, EMAIL, True, False),
        ):
            with self.subTest(operator_key=operator_key):
                ident, _ = await self.invitations.prepare(
                    "@bot:x",
                    operator_key,
                    {"kind": "instructor", "title": "Spanish 101"},
                    email,
                    "t3am" + operator_key[-3:],
                    NOW,
                    room_id=room,
                )
                if revoke:
                    await self.invitations.revoke(ident)
                if operator_key == "instructor:claiming":
                    # Being claimed: still open until the claim completes.
                    await self.invitations.reserve_creation(ident, TEACHER)
                status, answer = await self._invite()
                if blocked:
                    self.assertEqual(status, 409, answer)
                    self.assertEqual(answer["errcode"], ALREADY_INVITED)
                    await self.invitations.revoke(ident)
                else:
                    self.assertEqual(status, 200, answer)
                    await self.invitations.revoke_teacher_invitation(
                        answer["invitation_id"], ROOM
                    )
        self.assertEqual(len(self._sent()), 2)

    async def test_an_address_already_a_course_admin_is_refused(self):
        self.bound[EMAIL] = TEACHER
        self.admins.admins.add(TEACHER)
        status, answer = await self._invite()
        self.assertEqual(status, 409)
        self.assertEqual(answer["errcode"], ALREADY_ADMIN)
        self.assertEqual(self._sent(), [])

    async def test_a_refused_address_reads_not_sent(self):
        self.refusals.address_standing.return_value = SimpleNamespace(
            refused=True, suppressed=False
        )
        status, view = await self._invite()
        self.assertEqual(status, 200)
        self.assertEqual(view["state"], "not_sent")
        self.assertEqual(view["delivery_outcome"], "contact_refused")
        self.assertEqual(self._sent(), [])


class TestSentTime(_TeacherBase):
    async def test_the_latest_accepted_send_is_the_sent_time(self):
        _, view = await self._invite()
        real = self.invitations.status

        async def with_deliveries(invitation_id):
            answer = dict(await real(invitation_id))
            answer["deliveries"] = [
                {"created_at_ms": 50, "finished_at_ms": 900, "outcome": "accepted"},
                {"created_at_ms": 60, "finished_at_ms": 70, "outcome": "accepted"},
                {"created_at_ms": 80, "finished_at_ms": 2000, "outcome": "failed"},
                {"created_at_ms": 95, "finished_at_ms": None, "outcome": "accepted"},
            ]
            return answer

        with patch.object(self.invitations, "status", side_effect=with_deliveries):
            [row] = (await self.logic.list(OWNER, {"room_id": ROOM}))[1]["invitations"]
        # The latest accepted send, by when it finished (or began, if unrecorded);
        # a later failed attempt is not a send.
        self.assertEqual(row["sent_at_ms"], 900)


class TestSchedule(_TeacherBase):
    async def test_a_scheduled_invitation_is_emailed_once_when_due(self):
        send_at = NOW + DAY_MS
        status, view = await self._invite(send_at_ms=send_at)
        self.assertEqual(status, 200, view)
        self.assertEqual(view["state"], "scheduled")
        self.assertEqual(view["send_at_ms"], send_at)
        self.assertIsNone(view["sent_at_ms"])
        self.assertEqual(self._sent(), [])

        await self.logic.run_due()
        self.assertEqual(self._sent(), [])

        self.now = send_at
        self.api._hs.get_clock.return_value.time_msec.return_value = 5151
        await self.logic.run_due()
        await self.logic.run_due()
        [mail] = self._sent()
        self.assertEqual(mail["email_address"], EMAIL)
        self.assertIn("Ana Owner", mail["body"])
        [row] = (await self.logic.list(OWNER, {"room_id": ROOM}))[1]["invitations"]
        self.assertEqual(row["state"], "sent")
        self.assertIsNone(row["send_at_ms"])
        # When the due send went, not when it was scheduled.
        self.assertEqual(row["sent_at_ms"], 5151)

    async def test_a_withdrawn_scheduled_invitation_is_never_emailed(self):
        _, view = await self._invite(send_at_ms=NOW + DAY_MS)
        status, answer = await self.logic.withdraw(
            OWNER, {"room_id": ROOM, "invitation_id": view["invitation_id"]}
        )
        self.assertEqual((status, answer["status"]), (200, "revoked"))
        self.now = NOW + 2 * DAY_MS
        await self.logic.run_due()
        self.assertEqual(self._sent(), [])

    async def test_a_failed_tick_is_reported_and_does_not_raise(self):
        await self._invite(send_at_ms=NOW + DAY_MS)
        self.now = NOW + DAY_MS
        self.mailer.send_course_reminder.side_effect = RuntimeError("smtp down")
        with patch(f"{MODULE}.report_failure") as report:
            await self.logic.run_due()
        # The sender records the failed attempt itself; nothing escapes the tick.
        report.assert_not_called()
        [row] = (await self.logic.list(OWNER, {"room_id": ROOM}))[1]["invitations"]
        self.assertEqual(row["state"], "not_sent")
        self.assertIsNone(row["sent_at_ms"])
        await self.logic.run_due()
        self.assertEqual(self.mailer.send_course_reminder.await_count, 1)


class TestListAndWithdraw(_TeacherBase):
    async def test_lists_waiting_dashboard_invitations_only(self):
        _, mine = await self._invite()
        # The team's own invitation into the same course is not the dashboard's.
        await self.invitations.prepare(
            "@bot:x",
            "instructor:abc",
            {"kind": "instructor", "title": "Spanish 101"},
            "team-made@school.example",
            "t3amcd1",
            NOW,
            room_id=ROOM,
        )
        status, answer = await self.logic.list(OWNER, {"room_id": ROOM})
        self.assertEqual(status, 200)
        self.assertEqual(
            [r["invitation_id"] for r in answer["invitations"]],
            [mine["invitation_id"]],
        )
        # The operator list the engagement runner reads tells the two apart,
        # so the runner skips the dashboard's (it emails nothing for them).
        sources = {
            r["invitation_id"]: r["source"]
            for r in await self.invitations.list_instructor("prepared")
        }
        self.assertEqual(sources[mine["invitation_id"]], "dashboard")
        self.assertEqual(set(sources.values()), {"dashboard", "operator"})

    async def test_withdraw_then_invite_again(self):
        _, first = await self._invite()
        status, _ = await self.logic.withdraw(
            OWNER, {"room_id": ROOM, "invitation_id": first["invitation_id"]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            (await self.invitations.get(first["invitation_id"]))["status"], "revoked"
        )
        self.assertEqual(
            (await self.logic.list(OWNER, {"room_id": ROOM}))[1]["invitations"], []
        )
        status, second = await self._invite()
        self.assertEqual(status, 200)
        self.assertNotEqual(second["invitation_id"], first["invitation_id"])

    async def test_withdraw_refuses_what_it_does_not_own(self):
        ident, _ = await self.invitations.prepare(
            "@bot:x",
            "instructor:abc",
            {"kind": "instructor"},
            "team-made@school.example",
            "t3amcd1",
            NOW,
            room_id=ROOM,
        )
        for invitation_id in (ident, "missing"):
            status, _ = await self.logic.withdraw(
                OWNER, {"room_id": ROOM, "invitation_id": invitation_id}
            )
            self.assertEqual(status, 404)
        self.assertEqual((await self.invitations.get(ident))["status"], "prepared")
        status, _ = await self.logic.withdraw(OWNER, {"room_id": ROOM})
        self.assertEqual(status, 400)


class TestClaim(_TeacherBase):
    async def test_the_invited_teacher_becomes_a_course_admin(self):
        _, view = await self._invite()
        invitation = await self.invitations.get(view["invitation_id"])
        room = await self.provisioner.claim_instructor(invitation, TEACHER)
        self.assertEqual(room, ROOM)
        levels = self.room.state[("m.room.power_levels", "")].content
        self.assertEqual(levels["users"][TEACHER], 100)
        self.assertEqual(
            (await self.invitations.get(view["invitation_id"]))["status"], "completed"
        )
        # No longer waiting, so no longer listed.
        self.assertEqual(
            (await self.logic.list(OWNER, {"room_id": ROOM}))[1]["invitations"], []
        )

    async def test_signing_in_with_the_invited_address_finds_it(self):
        _, view = await self._invite()
        found = await self.invitations.prepared_for_emails([EMAIL])
        self.assertEqual([r["invitation_id"] for r in found], [view["invitation_id"]])


class TestResource(_TeacherBase):
    async def _route(self, method: str, postpath: list, body: Any = None, args=None):
        request = MagicMock()
        request.postpath = postpath
        request.args = args or {}
        resource = TeacherInvitationsResource(
            self.api, self.logic, MagicMock(is_rate_limited=lambda _: False)
        )
        requester = MagicMock()
        requester.user.to_string.return_value = OWNER
        resource._auth.get_user_by_req = AsyncMock(return_value=requester)
        with patch(f"{MODULE}.read_json", return_value=body):
            return await resource._dispatch(request, method)

    async def test_routes(self):
        status, view = await self._route("POST", [], {"room_id": ROOM, "email": EMAIL})
        self.assertEqual(status, 200)
        status, listed = await self._route(
            "GET", [], args={b"room_id": [ROOM.encode()]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(listed["invitations"]), 1)
        status, _ = await self._route(
            "POST",
            [b"withdraw"],
            {"room_id": ROOM, "invitation_id": view["invitation_id"]},
        )
        self.assertEqual(status, 200)
        status, _ = await self._route("POST", [b"other"], {})
        self.assertEqual(status, 404)
        status, _ = await self._route("GET", [b"withdraw"])
        self.assertEqual(status, 404)

    async def test_rate_limited_and_unauthenticated(self):
        from synapse.api.errors import MissingClientTokenError

        request = MagicMock(postpath=[], args={})
        limited = TeacherInvitationsResource(
            self.api, self.logic, MagicMock(is_rate_limited=lambda _: True)
        )
        limited._auth.get_user_by_req = AsyncMock(return_value=MagicMock())
        self.assertEqual((await limited._dispatch(request, "GET"))[0], 429)
        limited._auth.get_user_by_req = AsyncMock(side_effect=MissingClientTokenError())
        self.assertEqual((await limited._dispatch(request, "GET"))[0], 401)
