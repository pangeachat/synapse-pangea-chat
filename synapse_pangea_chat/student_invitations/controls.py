"""What a managed student may do (pangeachat/.github#799, managed-accounts
"What the course admin controls"), answered from their managed records and
each managing course's ``pangea.course_management`` event, and enforced from
Synapse's spam-checker callbacks.

Every managing course must allow an action (the stricter wins); a course's
controls skip the student while they are its admin. A room a course owns
(``moderation.courses``) needs ``other_courses``; a direct message is a room no
course owns whose joined and invited members are two people, and needs
``dms`` both ways; a call event needs ``calls`` in any room, both ways in a
direct message and in a course room of two. The admins of every managing course and the configured
always-reachable accounts can always be messaged and called. A state that
cannot be read raises, and the request fails: never allowed by default.
"""

from __future__ import annotations

import logging
from typing import (
    Any,
    Collection,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Literal,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from synapse.api.errors import Codes
from synapse.module_api import NOT_SPAM

from synapse_pangea_chat.blocked_join_gate import set_membership
from synapse_pangea_chat.joined_via import REMOVED_BY, VIA_RESTORED, module_write
from synapse_pangea_chat.moderation.courses import ChatCourses
from synapse_pangea_chat.protected_refusal import (
    CONTROL_BY_FIELD,
    CONTROL_FIELD,
    THEM,
    YOU,
    requester,
)
from synapse_pangea_chat.room_code.get_inviter_user import get_inviter_user
from synapse_pangea_chat.student_invitations.protected import (
    CONTROLS,
    COURSE_MANAGEMENT,
    DEFAULTS,
    is_protected,
    management,
)
from synapse_pangea_chat.student_invitations.report import report_failure

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.student_invitations.controls"
)

OTHER_COURSES, DMS, CALLS = CONTROLS
OUTSIDE, IN_COURSE = DEFAULTS
# The refusal when a managed party's controls cannot be read.
UNAVAILABLE = "unavailable"
# How often each process re-reads who is managed, for other processes' writes.
REFRESH_MS = 60_000
# Every event of a call, by namespace: the VoIP and group-call events the
# Matrix SDK sends, and MatrixRTC's, which the app's ring and decline are
# (MSC4075 notification, MSC4310 decline, MSC4143 membership, each under its
# stable ``m.rtc.`` name too, and Element Call's keys). A ring is what starts a
# call, so the calls control has to see it whatever name it travels under.
CALL_PREFIXES = (
    "m.call.",
    "org.matrix.call.",
    "com.famedly.call.",
    "org.matrix.msc3401.call",
    "m.rtc.",
    "org.matrix.msc4075.",
    "org.matrix.msc4310.",
    "org.matrix.msc4143.rtc.",
    "io.element.call.",
)
SPACE = "m.space"
# The reason on the removal after a member declines management.
DECLINED_REASON = "Declined to have the account managed by this Protected course"

Answer = Union[Literal["NOT_SPAM"], Tuple[Codes, dict]]


class Managing(NamedTuple):
    """One course managing the student: its controls (``management``) and
    whether the student is its admin."""

    room_id: str
    controls: Dict[str, Any]
    is_admin: bool


def _need(course: Managing, inside: bool, name: str) -> Optional[str]:
    group = IN_COURSE if inside else OUTSIDE
    return None if course.controls[group][name] else f"{group}.{name}"


def _first(courses: Sequence[Managing], inside: Any, name: str) -> Optional[str]:
    """The first refusal among the courses that are not the student's to
    admin; ``inside(course)`` says whether the action is within it."""
    for course in courses:
        if not course.is_admin:
            refusal = _need(course, inside(course), name)
            if refusal is not None:
                return refusal
    return None


def in_room(
    courses: Sequence[Managing],
    room_id: str,
    owners: Collection[str],
    own: Collection[str] = (),
) -> Optional[str]:
    """Joining, or being and sending in, a room the courses ``owners`` own:
    inside a managing course when it owns the room, and always allowed in
    that course's own space.

    A room every owner of which manages the student is never another course
    to a sibling managing course: only its owners' in-course controls apply,
    so being managed by two courses never takes the student out of either.
    A room shared with any course that does not manage them stays another
    course to the rest, or a shared room would lift their outside controls.
    ``own`` (the removal path only) adds the courses asking the student, so
    a pending ask never takes them out of that course's own rooms; it lifts
    no outside control for joining, sending or inviting."""
    if not owners:
        return None
    others = [course for course in courses if course.room_id != room_id]
    mine = {course.room_id for course in courses} | set(own)
    if all(owner in mine for owner in owners):
        others = [course for course in others if course.room_id in owners]
    return _first(others, lambda c: c.room_id in owners, OTHER_COURSES)


def with_person(
    courses: Sequence[Managing], name: str, classmate_in: Collection[str]
) -> Optional[str]:
    """A direct message or call with someone joined to ``classmate_in``."""
    return _first(courses, lambda c: c.room_id in classmate_in, name)


def call_in_room(courses: Sequence[Managing], owners: Collection[str]) -> Optional[str]:
    return _first(courses, lambda c: c.room_id in owners, CALLS)


def outside(courses: Sequence[Managing], name: str) -> Optional[str]:
    """Browsing listed courses or creating one: outside every course."""
    return _first(courses, lambda _: False, name)


def effective(courses: Sequence[Managing]) -> Dict[str, Dict[str, bool]]:
    active = [course for course in courses if not course.is_admin]
    return {
        group: {name: all(c.controls[group][name] for c in active) for name in CONTROLS}
        for group in DEFAULTS
    }


def is_call(event_type: str) -> bool:
    return event_type.startswith(CALL_PREFIXES)


# A refusal and whose course's control it is (``YOU`` the requester's).
Refusal = Tuple[str, str]


def refused(control: Optional[str], by: str = YOU) -> Answer:
    if control is None:
        return NOT_SPAM
    return Codes.FORBIDDEN, {CONTROL_FIELD: control, CONTROL_BY_FIELD: by}


def answer(refusal: Optional[Refusal]) -> Answer:
    return NOT_SPAM if refusal is None else refused(*refusal)


def refused_for(control: Optional[str], party: str) -> Answer:
    """A refusal by ``party``'s own controls: "you" unless ``acting_for``
    names someone else as the requester."""
    asked = requester()
    return refused(control, YOU if asked in (None, party) else THEM)


def by_requester(parties: Sequence[Optional[str]]) -> Tuple[List[str], str]:
    """The parties with the requester's controls first, and the requester:
    the one ``acting_for`` names, else the first party (the change's own
    sender), so a refusal both sides give is "you"."""
    asked = requester() or parties[0]
    present = [p for p in parties if p is not None]
    ordered = sorted(present, key=lambda p: p != asked)
    return ordered, str(asked)


class Controls:
    """The spam-checker callbacks, the caller's status, and ``reconcile``,
    which takes a student out of the course rooms the controls refuse and
    puts them back into the ones they allow."""

    def __init__(
        self,
        api: Any,
        store: Any,
        admins: Any,
        joiner: Any,
        reachable: Collection[str],
    ) -> None:
        self._api = api
        self._main = api._hs.get_datastores().main
        self._store = store
        self._admins = admins
        self._joiner = joiner
        self._reachable = frozenset(reachable)
        self._courses = ChatCourses.from_homeserver(api._hs)
        # Who a Protected course manages, read once per process, then kept up
        # by the module's own writes and a periodic refresh. An action no
        # managed user is party to never reads anything else of the module's.
        self._managed: Optional[FrozenSet[str]] = None
        # Students a reconcile failed for, reconciled again on the next
        # refresh tick. In memory: a restart loses them until another
        # reconcile.
        self._retry: Set[str] = set()

    def register(self) -> None:
        self._api.register_spam_checker_callbacks(
            check_event_for_spam=self.check_event_for_spam,
            user_may_join_room=self.user_may_join_room,
            user_may_invite=self.user_may_invite,
            user_may_send_3pid_invite=self.user_may_send_3pid_invite,
            user_may_create_room=self.user_may_create_room,
        )
        self._api.looping_background_call(
            self._refresh_or_report, REFRESH_MS, run_on_all_instances=True
        )

    # --- who is managed ---

    async def refresh(self) -> None:
        rows = await self._store.managed_rows()
        protected = set()
        for room_id in {room_id for _, room_id in rows}:
            state = await self._api.get_room_state(room_id, [(COURSE_MANAGEMENT, "")])
            if is_protected(state):
                protected.add(room_id)
        self._managed = frozenset(u for u, room_id in rows if room_id in protected)

    async def _refresh_or_report(self) -> None:
        if self._retry:
            retry, self._retry = self._retry, set()
            self.reconcile_later(retry)
        try:
            await self.refresh()
        except Exception as error:
            # silent-ok: the last set read stays in use; reported
            report_failure("protected controls refresh", error)

    async def known(self) -> FrozenSet[str]:
        """The set; a failed first read leaves it empty until the next
        refresh, so requests do not each retry it."""
        if self._managed is None:
            try:
                await self.refresh()
            finally:
                if self._managed is None:
                    self._managed = frozenset()
        return self._managed

    async def _involves(self, users: Iterable[Optional[str]]) -> bool:
        known = await self.known()
        return any(user in known for user in users if user)

    async def _in_small_room(self, user_id: str, room_id: str) -> bool:
        """``user_id`` or, in a room of two joined members at most (a DM),
        the other is managed. Synapse's cached joined members, read only once
        someone is managed."""
        known = await self.known()
        if not known:
            return False
        if user_id in known:
            return True
        joined = await self._main.get_users_in_room(room_id)
        return len(joined) <= 2 and any(user in known for user in joined)

    async def _guard(self, what: str, involved: Any, decide: Any) -> Answer:
        """``decide()`` only for an action a managed user is party to: before
        that is known a failure allows, after it refuses."""
        try:
            if not await involved:
                return NOT_SPAM
        except Exception as error:
            # silent-ok: no managed party established, so the action is not this module's to fail; reported
            report_failure(f"protected controls {what}", error)
            return NOT_SPAM
        try:
            return await decide()
        except Exception as error:
            report_failure(f"protected controls {what}", error)
            return refused(UNAVAILABLE)

    # --- reads ---

    async def managing(self, user_ids: Iterable[str]) -> Dict[str, List[Managing]]:
        """Each managed user's managing courses; users not managed are left
        out. Every seat claim writes a managed record, in any course: only a
        Protected course's manages."""
        rows = await self._store.managing_courses(sorted(set(user_ids)))
        result: Dict[str, List[Managing]] = {}
        for user_id, room_ids in rows.items():
            for room_id in room_ids:
                state = await self._api.get_room_state(
                    room_id, [(COURSE_MANAGEMENT, "")]
                )
                if not is_protected(state):
                    continue
                result.setdefault(user_id, []).append(
                    Managing(
                        room_id,
                        management(state[(COURSE_MANAGEMENT, "")].content),
                        await self._admins.is_course_admin(room_id, user_id),
                    )
                )
        return result

    async def protected_courses(self, user_id: str) -> Tuple[str, ...]:
        """The Protected courses managing ``user_id``, whose Safety pages
        list what moderation flags from them in any chat. Read from the
        records, not the per-process set: Tier 2 runs on the background
        instance, which can learn of a new managed student up to a refresh
        late. Raises when the records cannot be read; the recorder logs it."""
        courses = (await self.managing([user_id])).get(user_id, [])
        return tuple(course.room_id for course in courses)

    async def _owners(self, room_id: str) -> Tuple[str, ...]:
        return await self._courses.for_room(room_id, self._courses.position_now())

    async def _members(self, room_id: str) -> Set[str]:
        """Joined and invited members."""
        state = await self._api.get_room_state(room_id, [("m.room.member", None)])
        return {
            user_id
            for (_, user_id), event in state.items()
            if event.content.get("membership") in ("join", "invite")
        }

    async def _dm_other(self, room_id: str, user_id: str) -> Optional[str]:
        """The other person when the room's joined and invited members are
        ``user_id`` and one other; whether a course owns it is checked
        later."""
        if len(await self._main.get_users_in_room(room_id)) > 2:
            return None
        others = await self._members(room_id) - {user_id}
        return next(iter(others)) if len(others) == 1 else None

    async def _always_reachable(self, courses: Sequence[Managing], other: str) -> bool:
        """``other`` is a configured always-reachable account or an admin of
        one of the managing ``courses``."""
        if other in self._reachable:
            return True
        for course in courses:
            if await self._admins.is_course_admin(course.room_id, other):
                return True
        return False

    async def _with(
        self, courses: Sequence[Managing], other: str, names: Sequence[str]
    ) -> Optional[str]:
        """A direct message (and, for a call, a call) with ``other``."""
        if await self._always_reachable(courses, other):
            return None
        classmate_in = set()
        for course in courses:
            (
                membership,
                _,
            ) = await self._main.get_local_current_membership_for_user_in_room(
                other, course.room_id
            )
            if membership == "join":
                classmate_in.add(course.room_id)
        for name in names:
            refusal = with_person(courses, name, classmate_in)
            if refusal is not None:
                return refusal
        return None

    async def _both_ways(
        self,
        managed: Dict[str, List[Managing]],
        pair: Tuple[str, str],
        names: Sequence[str],
    ) -> Optional[Refusal]:
        """``pair`` is (sender, other); the requester's controls first."""
        ordered, asked = by_requester(pair)
        for user_id in ordered:
            other = pair[1] if user_id == pair[0] else pair[0]
            if user_id in managed:
                refusal = await self._with(managed[user_id], other, names)
                if refusal is not None:
                    return refusal, YOU if user_id == asked else THEM
        return None

    async def _calls_in_course_room(
        self,
        managed: Dict[str, List[Managing]],
        pair: Tuple[str, Optional[str]],
        owners: Collection[str],
    ) -> Optional[Refusal]:
        """A call in a course room: the sender's calls control and, in a room
        of two, the other person's too, so a classmate cannot call a student
        whose calls are off. The course's admins and the always-reachable can
        always call and be called. A group call checks the sender alone."""
        ordered, asked = by_requester(pair)
        for user_id in ordered:
            other = pair[1] if user_id == pair[0] else pair[0]
            if user_id not in managed:
                continue
            courses = managed[user_id]
            if other is not None and await self._always_reachable(courses, other):
                continue
            refusal = call_in_room(courses, owners)
            if refusal is not None:
                return refusal, YOU if user_id == asked else THEM
        return None

    async def _asking(self, user_id: str) -> List[str]:
        """The Protected courses asking ``user_id``, not yet answered, whose
        own rooms the removal path leaves them in (``in_room``)."""
        return await self._store.asked_courses(user_id)

    async def _present(
        self,
        managed: Dict[str, List[Managing]],
        room_id: str,
        owners: Collection[str],
        parties: Sequence[str],
    ) -> Answer:
        """Each managed party's being in a course room; ``parties`` start
        with the change's sender."""
        ordered, asked = by_requester(parties)
        for user_id in ordered:
            if user_id in managed:
                refusal = in_room(managed[user_id], room_id, owners)
                if refusal is not None:
                    return refused(refusal, YOU if user_id == asked else THEM)
        return NOT_SPAM

    # --- spam-checker callbacks ---

    async def check_event_for_spam(self, event: Any) -> Answer:
        involved = self._in_small_room(event.sender, event.room_id)
        return await self._guard("send", involved, lambda: self._send(event))

    async def user_may_join_room(
        self, user_id: str, room_id: str, is_invited: bool
    ) -> Answer:
        involved = self._in_small_room(user_id, room_id)
        return await self._guard("join", involved, lambda: self._join(user_id, room_id))

    async def user_may_invite(self, inviter: str, invitee: str, room_id: str) -> Answer:
        return await self._guard(
            "invite",
            self._involves([inviter, invitee]),
            lambda: self._invite(inviter, invitee, room_id),
        )

    async def user_may_send_3pid_invite(
        self, inviter: str, medium: str, address: str, room_id: str
    ) -> Answer:
        return await self._guard(
            "email invite",
            self._involves([inviter]),
            lambda: self._invite_email(inviter, room_id),
        )

    async def user_may_create_room(self, user_id: str, config: dict) -> Answer:
        invites = [u for u in config.get("invite") or [] if isinstance(u, str)]
        return await self._guard(
            "create",
            self._involves([user_id] + invites),
            lambda: self._create(user_id, config, invites),
        )

    # --- the decisions, for an action a managed user is party to ---

    async def _send(self, event: Any) -> Answer:
        sender, room_id = event.sender, event.room_id
        other = await self._dm_other(room_id, sender)
        managed = await self.managing([sender] + ([other] if other else []))
        if not managed:
            return NOT_SPAM
        call = is_call(event.type)
        if event.type == "m.room.redaction" and event.redacts:
            target = await self._main.get_event(event.redacts, allow_none=True)
            call = target is not None and is_call(target.type)
        owners = await self._owners(room_id)
        courses = managed.get(sender)
        if owners:
            refusal = in_room(courses, room_id, owners) if courses else None
            if refusal is not None:
                return refused_for(refusal, sender)
            if call:
                return answer(
                    await self._calls_in_course_room(managed, (sender, other), owners)
                )
            return NOT_SPAM
        if other is not None:
            names = (DMS, CALLS) if call else (DMS,)
            return answer(await self._both_ways(managed, (sender, other), names))
        return refused_for(
            call_in_room(courses, ()) if call and courses else None, sender
        )

    async def _join(self, user_id: str, room_id: str) -> Answer:
        other = await self._dm_other(room_id, user_id)
        managed = await self.managing([user_id] + ([other] if other else []))
        if not managed:
            return NOT_SPAM
        owners = await self._owners(room_id)
        if owners:
            return await self._present(managed, room_id, owners, [user_id])
        if other is None:
            return NOT_SPAM
        return answer(await self._both_ways(managed, (user_id, other), (DMS,)))

    async def _invite(self, inviter: str, invitee: str, room_id: str) -> Answer:
        managed = await self.managing([inviter, invitee])
        if not managed:
            return NOT_SPAM
        owners = await self._owners(room_id)
        if owners:
            return await self._present(managed, room_id, owners, [inviter, invitee])
        # In any room no course owns, an invitation between a managed student
        # and someone outside their courses needs the direct-messages control,
        # both ways (managed-accounts: someone outside "cannot message, invite
        # or call the student either"); a classmate needs the in-course one.
        return answer(await self._both_ways(managed, (inviter, invitee), (DMS,)))

    async def _invite_email(self, inviter: str, room_id: str) -> Answer:
        """An email invitation no account answers yet: someone outside."""
        managed = await self.managing([inviter])
        if not managed:
            return NOT_SPAM
        owners = await self._owners(room_id)
        if owners:
            return await self._present(managed, room_id, owners, [inviter])
        return refused_for(with_person(managed[inviter], DMS, ()), inviter)

    async def _create(self, user_id: str, config: dict, invites: List[str]) -> Answer:
        """A space is a course; each invitation the room is made with is
        judged as ``_invite`` judges it, so the room is refused whole rather
        than made with some invitations missing."""
        emails = config.get("invite_3pid") or []
        managed = await self.managing([user_id] + invites)
        if not managed:
            return NOT_SPAM
        creation = config.get("creation_content") or {}
        if user_id in managed and creation.get("type") == SPACE:
            refusal = outside(managed[user_id], OTHER_COURSES)
            if refusal is not None:
                return refused_for(refusal, user_id)
        for invitee in invites:
            pair_refusal = await self._both_ways(managed, (user_id, invitee), (DMS,))
            if pair_refusal is not None:
                return answer(pair_refusal)
        if emails and user_id in managed:
            return refused_for(with_person(managed[user_id], DMS, ()), user_id)
        return NOT_SPAM

    # --- the app and Browse ---

    async def status(self, user_id: str) -> Dict[str, Any]:
        """The caller's managing courses and effective controls."""
        courses: List[Managing] = []
        try:
            involved = await self._involves([user_id])
        except Exception as error:
            # silent-ok: no managed party established, so nothing to show; reported
            report_failure("protected controls status", error)
            involved = False
        if involved:
            courses = (await self.managing([user_id])).get(user_id, [])
        return {
            "courses": [
                {"room_id": c.room_id, "management": c.controls, "admin": c.is_admin}
                for c in courses
            ],
            "controls": effective(courses),
        }

    async def browse_refusal(self, user_id: str) -> Optional[str]:
        answer = await self._guard(
            "browse",
            self._involves([user_id]),
            lambda: self._browse(user_id),
        )
        return None if answer == NOT_SPAM else answer[1][CONTROL_FIELD]

    async def _browse(self, user_id: str) -> Answer:
        courses = (await self.managing([user_id])).get(user_id, [])
        return refused(outside(courses, OTHER_COURSES))

    # --- taking out and putting back ---

    async def remove_from_course(self, user_id: str, course_id: str) -> int:
        """Kick ``user_id`` (not ban) from the rooms of ``course_id`` they are
        joined to, its space last, as a joined admin of each room: a member
        who declined management (``answer``). Unmarked, so ``reconcile``
        never puts them back; a later join by code or link manages them.
        Returns the rooms they were removed from; raises on a failure, so a
        retried decline finishes it."""
        rooms = sorted(await self._main.get_rooms_for_user(user_id))
        removed = 0
        for room_id in sorted(rooms, key=lambda room: room == course_id):
            if course_id not in await self._owners(room_id):
                continue
            remover = await get_inviter_user(self._api, room_id)
            if remover is None:
                raise RuntimeError(f"no admin can remove a member from {room_id}")
            await set_membership(
                self._api,
                remover.to_string(),
                user_id,
                room_id,
                "leave",
                {"reason": DECLINED_REASON},
                ratelimit=False,
            )
            removed += 1
        return removed

    def reconcile_later(self, user_ids: Iterable[str]) -> None:
        """Called wherever management starts or changes, so it also adds the
        students to the set (a student not managed after all only costs the
        full check)."""
        users = list(user_ids)
        if self._managed is not None:
            self._managed |= frozenset(users)
        self._api.run_as_background_process(
            "pangea_protected_reconcile", self._reconcile_all, users
        )

    async def _reconcile_all(self, user_ids: List[str]) -> None:
        for user_id in user_ids:
            try:
                await self.reconcile(user_id)
            except Exception as error:
                self._retry.add(user_id)
                report_failure("protected controls reconcile", error, user=user_id)

    async def reconcile(self, user_id: str) -> None:
        """Leave the course rooms the controls refuse, marked ``REMOVED_BY``;
        rejoin the marked ones they allow (and every one once the student is
        no longer managed, as at graduation, which also drops them from the
        set)."""
        courses = (await self.managing([user_id])).get(user_id, [])
        if not courses and self._managed is not None:
            self._managed -= {user_id}
        asking = await self._asking(user_id)
        for room_id in sorted(await self._main.get_rooms_for_user(user_id)):
            try:
                await self._take_out(courses, user_id, room_id, asking)
            except Exception as error:
                # silent-ok: the other rooms go on; reported, and retried on the next refresh tick
                self._retry.add(user_id)
                report_failure(
                    "protected controls leave", error, room=room_id, user=user_id
                )
        left = await self._main.get_rooms_for_local_user_where_membership_is(
            user_id, ["leave"]
        )
        for room in left:
            try:
                await self._put_back(courses, user_id, room, asking)
            except Exception as error:
                # silent-ok: the other rooms go on; reported, and retried on the next refresh tick
                self._retry.add(user_id)
                report_failure(
                    "protected controls restore", error, room=room.room_id, user=user_id
                )

    async def _take_out(
        self,
        courses: Sequence[Managing],
        user_id: str,
        room_id: str,
        asking: Collection[str],
    ) -> None:
        control = in_room(courses, room_id, await self._owners(room_id), asking)
        if control is not None:
            with module_write():
                await self._api.update_room_membership(
                    user_id, user_id, room_id, "leave", {REMOVED_BY: control}
                )

    async def _put_back(
        self,
        courses: Sequence[Managing],
        user_id: str,
        room: Any,
        asking: Collection[str],
    ) -> None:
        """Rejoin a room the controls took the student out of, once they
        allow it. Not rate limited: the module restores what it removed, and
        a limit hit here would leave the student out with nothing to retry."""
        event = await self._main.get_event(room.event_id, allow_none=True)
        if event is None or REMOVED_BY not in event.content:
            return
        owners = await self._owners(room.room_id)
        if in_room(courses, room.room_id, owners, asking) is None:
            result = await self._joiner.force_join(
                room.room_id, user_id, via=VIA_RESTORED, ratelimit=False
            )
            if not result.get("success"):
                raise RuntimeError(f"restore into {room.room_id} failed")
