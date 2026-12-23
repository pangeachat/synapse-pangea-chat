"""The Protected course routes (pangeachat/.github#799), served as the
student invitation routes are: ``course_management/set`` and ``/members``
(course admin), ``/answer`` (the member asked), ``/mine`` (the caller's
managing courses, effective controls, unseen graduations and the courses
asking them), ``/verified`` (whether the caller is a verified educator),
``/graduate`` (course admin, one or all), ``/graduation_seen`` (the student),
``/suspend`` and ``/suspension`` (``suspension.py``)
and the Pangea team's, a Synapse server admin's: ``/manage_members``
(manages without asking) and ``/move`` (moves a student's management to
another Protected course)."""

from __future__ import annotations

from typing import Any, Awaitable, Callable, List, Optional, Tuple

from synapse.util.async_helpers import Linearizer
from synapse.util.frozenutils import unfreeze

from synapse_pangea_chat.joined_via import module_write
from synapse_pangea_chat.student_invitations.accounts import Accounts
from synapse_pangea_chat.student_invitations.api import (
    FORBIDDEN,
    NOT_FOUND,
    Result,
    _bad,
    _conflict,
    valid_room_id,
)
from synapse_pangea_chat.student_invitations.claim import CourseAdmins, now_ms
from synapse_pangea_chat.student_invitations.controls import Controls
from synapse_pangea_chat.student_invitations.graduation import Graduation
from synapse_pangea_chat.student_invitations.protected import (
    CONTROLS,
    COURSE_MANAGEMENT,
    COURSE_SETTINGS,
    DEFAULTS,
    KNOCK,
    PROTECTED_START,
    REQUIRE_ANALYTICS,
    how_joined,
    management,
    protected_since,
)
from synapse_pangea_chat.student_invitations.report import report_failure
from synapse_pangea_chat.student_invitations.store import (
    ASKED,
    DECLINED,
    MANAGED,
    StudentInvitationStore,
)
from synapse_pangea_chat.student_invitations.verified_educators import (
    VerificationUnavailable,
)

MAX_MEMBERS = 500
TEAM_ONLY = (403, {"error": "Forbidden", "errcode": "M_FORBIDDEN"})
NOT_PROTECTED = ("ORG.PANGEA.NOT_PROTECTED", "The course is not Protected")
NOT_VERIFIED = (
    403,
    {
        "error": "Only a verified educator can make a course Protected",
        "errcode": "ORG.PANGEA.NOT_VERIFIED_EDUCATOR",
    },
)
# The verified-educator record could not be read: not a no, so the teacher
# is told to try again rather than that they are not verified.
VERIFICATION_UNAVAILABLE = (
    503,
    {
        "error": "Could not check educator verification, try again",
        "errcode": "ORG.PANGEA.VERIFICATION_UNAVAILABLE",
    },
)


def _wanted(current: dict, body: dict) -> Optional[dict]:
    """The event content the body asks for, over the current one; None when
    the body is malformed."""
    wanted = {"protected": current["protected"]}
    if "protected" in body:
        if not isinstance(body["protected"], bool):
            return None
        wanted["protected"] = body["protected"]
    for group in DEFAULTS:
        given = body.get(group, {})
        if not isinstance(given, dict) or not all(
            name in CONTROLS and isinstance(on, bool) for name, on in given.items()
        ):
            return None
        wanted[group] = {**current[group], **given}
    if wanted["protected"] and not current["protected"]:
        # A course made Protected now starts with images and videos off
        # outside it and on in it; one Protected before the switches keeps
        # them (no key: on).
        for (group, name), on in PROTECTED_START.items():
            if name not in body.get(group, {}):
                wanted[group][name] = on
    return wanted


class ProtectedCourseHandlers:
    def __init__(
        self,
        api: Any,
        store: StudentInvitationStore,
        admins: CourseAdmins,
        accounts: Accounts,
        unmanaged: Callable[[str, str], Awaitable[bool]],
        verified: Callable[[str], Awaitable[bool]],
        controls: Controls,
        graduation: Graduation,
        share: Callable[[str, str], None] = lambda _room, _user: None,
        suspensions: Any = None,
    ) -> None:
        self._api = api
        self._main = api._hs.get_datastores().main
        self._store = store
        self._admins = admins
        self._accounts = accounts
        self._unmanaged = unmanaged
        # Whether an account is a verified educator (verified_educators.py).
        self._verified = verified
        self._controls = controls
        self._graduation = graduation
        # Shares a student's analytics with the course's admins once they are
        # managed by an answer, the team, or a move (``course_share``).
        self._share = share
        # Whether each account is suspended (``suspension.py``), for the
        # roster and the student's own read.
        self._suspensions = suspensions
        self._locks = Linearizer("pangea_course_management", clock=api._hs.get_clock())

    def _room(self, args: Any) -> Optional[str]:
        return valid_room_id(args.get("room_id")) if isinstance(args, dict) else None

    async def set(self, caller: str, body: Any) -> Result:
        room_id = self._room(body)
        if room_id is None:
            return _bad("'room_id' must be a valid Matrix room ID")
        if not await self._admins.is_course_admin(room_id, caller):
            return 403, FORBIDDEN
        # One update of a course at a time in this process, read inside the
        # lock: a stale read never overwrites a newer write. Across processes
        # the rules refuse turning protection off (``ProtectedRules``).
        async with self._locks.queue(room_id):
            return await self._set(room_id, caller, body)

    async def _set(self, room_id: str, caller: str, body: Any) -> Result:
        state = await self._api.get_room_state(
            room_id,
            [
                (COURSE_MANAGEMENT, ""),
                ("m.room.join_rules", ""),
                (COURSE_SETTINGS, ""),
            ],
        )
        event = state.get((COURSE_MANAGEMENT, ""))
        current = management(event.content if event is not None else None)
        wanted = _wanted(current, body)
        if wanted is None:
            return _bad("'protected' and each control must be booleans")
        if current["protected"] and not wanted["protected"]:
            return _conflict("ORG.PANGEA.PROTECTED_STAYS", "A course stays Protected")
        turning_on = wanted["protected"] and not current["protected"]
        if turning_on:
            verified = await self._is_verified(caller, room_id)
            if verified is None:
                return VERIFICATION_UNAVAILABLE
            if not verified:
                return NOT_VERIFIED
        if wanted["protected"]:
            await self._api.public_room_list_manager.remove_room_from_public_room_list(
                room_id
            )
            rules = state.get(("m.room.join_rules", ""))
            content = unfreeze(rules.content) if rules is not None else {}
            if content.get("join_rule") != KNOCK:
                await self._api.create_and_send_event_into_room(
                    {
                        "type": "m.room.join_rules",
                        "room_id": room_id,
                        "sender": caller,
                        "state_key": "",
                        "content": {**content, "join_rule": KNOCK},
                    }
                )
            settings = state.get((COURSE_SETTINGS, ""))
            content = unfreeze(settings.content) if settings is not None else {}
            if content.get(REQUIRE_ANALYTICS) is not True:
                # Its students' analytics are shared with its admins on
                # joining, as the course toggle does, never asked for.
                await self._api.create_and_send_event_into_room(
                    {
                        "type": COURSE_SETTINGS,
                        "room_id": room_id,
                        "sender": caller,
                        "state_key": "",
                        "content": {**content, REQUIRE_ANALYTICS: True},
                    }
                )
        if wanted != current:
            with module_write():
                await self._api.create_and_send_event_into_room(
                    {
                        "type": COURSE_MANAGEMENT,
                        "room_id": room_id,
                        "sender": caller,
                        "state_key": "",
                        "content": wanted,
                    }
                )
        # The course made Protected is one course-level row too, so the
        # history names who did it and when.
        changes = ["protected=on"] if turning_on else []
        changes += [
            f"{group}.{name}={'on' if wanted[group][name] else 'off'}"
            for group in DEFAULTS
            for name in CONTROLS
            if wanted[group][name] != current[group][name]
        ]
        if changes:
            await self._store.record_control_change(room_id, caller, now_ms(), changes)
        # Last, and on every update of a Protected course, not only the one
        # turning it on: asking is the one step derived from state, so a
        # retry finishes a setup that failed after the flag.
        asked = await self._ask(room_id, caller) if wanted["protected"] else []
        return 200, {"management": wanted, "asked": asked}

    async def _is_verified(self, caller: str, room_id: str = "") -> Optional[bool]:
        """Whether the caller is a verified educator; None, reported, when
        the record cannot be read."""
        try:
            return await self._verified(caller)
        except VerificationUnavailable as error:
            report_failure("verified educator check", error, room=room_id)
            return None

    async def verified(self, caller: str) -> Result:
        """Whether the caller may make a course Protected, so the app shows
        the choice only to a verified educator."""
        verified = await self._is_verified(caller)
        if verified is None:
            return VERIFICATION_UNAVAILABLE
        return 200, {"verified": verified}

    async def _ask(self, room_id: str, caller: str) -> List[str]:
        """Ask each member already in the course when it became Protected
        (``store.ask``). Members are asked after the flag, so the join hook
        covers anyone joining from then on; records made since are the
        hook's or an answer's, and are left alone."""
        state = await self._api.get_room_state(
            room_id, [("m.room.member", None), (COURSE_MANAGEMENT, "")]
        )
        since = await protected_since(self._main, state.get((COURSE_MANAGEMENT, "")))
        members: List[Tuple[str, str, Optional[int]]] = []
        for (kind, user_id), member in state.items():
            if kind != "m.room.member" or member.content.get("membership") != "join":
                continue
            if await self._unmanaged(room_id, user_id):
                continue
            via, joined_at_ms = await how_joined(self._main, member)
            members.append((user_id, via, joined_at_ms))
        return await self._store.ask(room_id, members, caller, now_ms(), since)

    async def members(self, caller: str, query: Any) -> Result:
        room_id = self._room(query)
        if room_id is None:
            return _bad("'room_id' must be a valid Matrix room ID")
        if not await self._admins.is_course_admin(room_id, caller):
            return 403, FORBIDDEN
        members = await self._store.managed_in_room(room_id)
        if self._suspensions is not None:
            suspended = await self._suspensions.suspended(
                [m["user_id"] for m in members]
            )
            for m in members:
                m["suspended"] = m["user_id"] in suspended
        return 200, {"members": members}

    async def left_unseen(self, caller: str, query: Any) -> Result:
        """How many students left this course since ``since_ms`` and are still
        out (their newest ledger row after it is ``left``), and that newest
        row's time, so the dashboard marks seen up to what it counted
        (``store.left_since``). A course admin's read, as ``members`` is."""
        room_id = self._room(query)
        if room_id is None:
            return _bad("'room_id' must be a valid Matrix room ID")
        raw = query.get("since_ms")
        if not (isinstance(raw, str) and raw.isdigit() and len(raw) <= 15):
            return _bad("'since_ms' must be milliseconds since the epoch")
        if not await self._admins.is_course_admin(room_id, caller):
            return 403, FORBIDDEN
        count, newest = await self._store.left_since(room_id, int(raw))
        return 200, {"count": count, "newest_ts_ms": newest}

    async def answer(self, caller: str, body: Any) -> Result:
        room_id = self._room(body)
        if room_id is None or not isinstance(body.get("accept"), bool):
            return _bad("'room_id' and 'accept' are required")
        accept = body["accept"]
        if accept and not await self._in_course(caller, room_id):
            return 404, NOT_FOUND
        # A decline may be repeated, so one whose removal failed finishes it.
        status = await self._store.answer(
            room_id,
            caller,
            accept=accept,
            actor=caller,
            now_ms=now_ms(),
            from_statuses=(ASKED,) if accept else (ASKED, DECLINED),
        )
        if status is None:
            return 404, NOT_FOUND
        if status == MANAGED:
            self._share(room_id, caller)
        if status == DECLINED and not await self._unmanaged(room_id, caller):
            # Being in a Protected course means being managed (owner,
            # 2026-11-30): declining removes the member from the course and
            # its rooms, recorded once they are out; a later join by code or
            # link manages them. A course admin is never managed, so their
            # decline is only recorded. After the reply: a course's rooms
            # outlast the app's wait (client#10030).
            self._api.run_as_background_process(
                "pangea_course_management_remove_declined",
                self._remove_declined,
                caller,
                room_id,
            )
        return 200, {"status": status}

    async def _in_course(self, user_id: str, room_id: str) -> bool:
        """A course's question stands only while the student is in it. One who
        left, was removed, or whose course was deleted has nothing to accept."""
        return await self._accounts.membership(room_id, user_id) == "join"

    async def _remove_declined(self, user_id: str, room_id: str) -> None:
        """Take a declined member out of the course, then record it. Never
        raises: a failure is reported, and declining again finishes it
        (``remove_from_course`` and ``record_removal`` are both safe to
        repeat)."""
        try:
            # Under the course's lock, which the team's ``manage`` takes too,
            # and read now: a student managed again is not removed.
            async with self._locks.queue(room_id):
                record = await self._store.managed_record(user_id, room_id)
                if record is None or record["status"] != DECLINED:
                    return
                await self._controls.remove_from_course(user_id, room_id)
                await self._store.record_removal(room_id, user_id, now_ms())
        except Exception as error:
            report_failure("declined member removal", error, room=room_id)

    async def mine(self, caller: str) -> Result:
        status = await self._controls.status(caller)
        status["graduations"] = await self._store.unseen_graduations(caller)
        # The courses waiting on the caller's answer, so the app can ask.
        status["asked"] = [
            {"room_id": room_id}
            for room_id in await self._store.asked_courses(caller)
            if await self._in_course(caller, room_id)
        ]
        if self._suspensions is not None:
            _, status["suspension"] = await self._suspensions.mine(caller)
        return 200, status

    async def graduate(self, caller: str, body: Any) -> Result:
        """Graduate ``user_ids``, or with ``all`` every managed student."""
        room_id = self._room(body)
        user_ids = body.get("user_ids") if isinstance(body, dict) else None
        everyone = isinstance(body, dict) and body.get("all") is True
        listed = (
            isinstance(user_ids, list)
            and 1 <= len(user_ids) <= MAX_MEMBERS
            and all(isinstance(u, str) for u in user_ids)
        )
        if room_id is None or everyone == listed:
            return _bad("'room_id' and either 'user_ids' or 'all' are required")
        if not await self._admins.is_course_admin(room_id, caller):
            return 403, FORBIDDEN
        if not await self._admins.is_protected(room_id):
            return _conflict(*NOT_PROTECTED)
        wanted = None if everyone else user_ids
        graduated = await self._store.graduate(room_id, wanted, caller, now_ms())
        # The effects run on every graduated student asked for, not only the
        # new ones, so a retry repairs effects that failed; they are
        # idempotent (``Graduation``).
        self._graduation.later(room_id, await self._store.graduates(room_id, wanted))
        return 200, {"graduated": graduated}

    async def graduation_seen(self, caller: str, body: Any) -> Result:
        room_id = self._room(body)
        if room_id is None:
            return _bad("'room_id' must be a valid Matrix room ID")
        if not await self._store.see_graduation(caller, room_id, now_ms()):
            return 404, NOT_FOUND
        return 200, {}

    async def move(self, caller: str, body: Any) -> Result:
        """The team moves a student's management to another Protected course
        in one step; their memberships are moved with the existing tools."""
        args = body if isinstance(body, dict) else {}
        source = valid_room_id(args.get("from_room_id"))
        target = valid_room_id(args.get("to_room_id"))
        user_id = args.get("user_id")
        if source is None or target is None or source == target:
            return _bad("'from_room_id' and a different 'to_room_id' are required")
        if not isinstance(user_id, str):
            return _bad("'user_id' is required")
        if not await self._accounts.is_server_admin(caller):
            return TEAM_ONLY
        # A record only manages in a Protected course (``Controls.managing``).
        for room_id in (source, target):
            if not await self._admins.is_protected(room_id):
                return _conflict(*NOT_PROTECTED)
        if not await self._store.move_managed(
            user_id, source, target, caller, now_ms()
        ):
            return 404, NOT_FOUND
        self._share(target, user_id)
        return 200, {"moved": True}

    async def manage(self, caller: str, body: Any) -> Result:
        room_id = self._room(body)
        user_ids = body.get("user_ids") if isinstance(body, dict) else None
        if (
            room_id is None
            or not isinstance(user_ids, list)
            or not 1 <= len(user_ids) <= MAX_MEMBERS
            or not all(isinstance(u, str) for u in user_ids)
        ):
            return _bad(f"'room_id' and 1 to {MAX_MEMBERS} 'user_ids' are required")
        if not await self._accounts.is_server_admin(caller):
            return TEAM_ONLY
        managed = []
        # The course's lock: a declined member's removal holds it too.
        async with self._locks.queue(room_id):
            for user_id in user_ids:
                status = await self._store.answer(
                    room_id,
                    user_id,
                    accept=True,
                    actor=caller,
                    now_ms=now_ms(),
                    from_statuses=(ASKED, DECLINED),
                )
                if status is not None:
                    managed.append(user_id)
                    self._share(room_id, user_id)
        return 200, {"managed": managed}
