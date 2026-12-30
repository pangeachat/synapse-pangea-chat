"""What a student shares with a course, and who that lets into their analytics
room (#482).

The record is a state event, ``pangea.course_share``, in the student's own
analytics room, its state key the course's room id. ``{"by": ...}`` while the
student shares, ``{}`` once that ended:

* ``joined``: they joined a course that requires sharing;
* ``managed``: a Protected course manages them;
* ``allowed``: they tapped Allow. ``also`` then names whoever it let in who is
  below admin.

``{"asked": [...]}`` names the admins who asked for this course and have no
answer yet (#491). It lets nobody in, and counts while the student is in the
course and one of them is still its admin. A share or a Deny takes it away.

It counts only when the room's creator, the student, sent it. The module sends
it as them, and nobody else can: ``check_event_allowed`` refuses one a client
sends, a teacher's or the student's own.

``CourseShare._update`` is the one place a record is written or ended, for
every process. ``CourseShare.settle`` is the one place an admin is let in or
put out. Only the follower (``follower.py``) calls it, one change at a time: a
record that changes while it runs is the next change it handles.

A room from before the record has none. The first change that touches it
writes the missing ones (``_unrecorded``), so no course's admins lose a room
because their share was never written down."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
)

import attr
from synapse.api.constants import EventTypes
from synapse.api.errors import SynapseError
from synapse.types import create_requester

from synapse_pangea_chat.analytics_forward.consent import (
    COURSE_PLAN_TYPE,
    course_language,
    primary_subtag,
    profile_analytics_rooms,
)
from synapse_pangea_chat.analytics_push_suppression import (
    ANALYTICS_INVITE_REASON,
    ANALYTICS_ROOM_TYPE,
    ensure_analytics_invite_push_rule,
)
from synapse_pangea_chat.blocked_join_gate.blocked_join_gate import (
    server_initiated_join,
    set_membership,
)
from synapse_pangea_chat.blocked_join_gate.is_blocked_by_room_admin import (
    is_blocked_by_room_admin,
)
from synapse_pangea_chat.bot_user_ids import is_probable_bot_user_id
from synapse_pangea_chat.course_share.store import COURSE_SHARE, CourseShareStore
from synapse_pangea_chat.joined_via import (
    VIA_INSTRUCTOR,
    VIA_SHARE,
    is_module_write,
    module_write,
    named,
)
from synapse_pangea_chat.moderation.courses import is_course
from synapse_pangea_chat.student_invitations.protected import (
    COURSE_SETTINGS,
    REQUIRE_ANALYTICS,
    how_joined,
    prior_member,
)
from synapse_pangea_chat.student_invitations.report import report_failure

logger = logging.getLogger("synapse.module.synapse_pangea_chat.course_share")

JOINED = "joined"
MANAGED = "managed"
ALLOWED = "allowed"
#: A record is never replaced by a weaker one: what the student allowed
#: themselves outlives being managed.
_STRENGTH = {JOINED: 1, MANAGED: 2, ALLOWED: 3}

#: What an admin who asks is told (``CourseShare.ask``).
REQUESTED = "requested"
SHARED = "shared"
NOT_A_STUDENT = "not_a_student"
NO_ROOM = "no_room"
REFUSED = "refused"

#: On the invite an Allow sent before the record existed.
ALLOWED_BY_STUDENT = "org.pangea.analytics_allowed"

SPACE = "m.space"
JOIN = "join"
INVITE = "invite"
KNOCK = "knock"
LEAVE = "leave"
#: The step a record is written in. The other steps are the membership each
#: writes (``_step``).
RECORD = "record"
_LOCK = "pangea_course_share"
_STEP = "_pangea_course_share_step"
# How many profile changes back a member event is followed to its invite.
_MAX_PRIOR = 20

#: (course, person): someone who was the course's admin until the change being
#: handled, and so still proves a share from before the record.
WasAdmin = Optional[Tuple[str, str]]


def _names(value: Any) -> FrozenSet[str]:
    names = value if isinstance(value, (list, tuple)) else ()
    return frozenset(name for name in names if isinstance(name, str))


@contextmanager
def _step(name: str) -> Iterator[None]:
    """Notes on what a write raises which write it was, for the report made
    further up (``_failed_step``): Synapse's error does not say, and two
    writes can be refused with the same errcode (SYNAPSE-FB)."""
    try:
        yield
    except Exception as error:
        setattr(error, _STEP, name)
        raise


def _failed_step(error: BaseException) -> Optional[str]:
    """The write that failed, or None when it was not one of them."""
    return getattr(error, _STEP, None)


@attr.s(auto_attribs=True, frozen=True)
class Share:
    """One record. ``by`` is None once it ended, or before it started:
    ``asked`` may then name who is waiting for an answer."""

    by: Optional[str] = None
    also: FrozenSet[str] = frozenset()
    asked: FrozenSet[str] = frozenset()
    written_ms: int = attr.ib(default=0, eq=False)

    @classmethod
    def read(cls, event: Any) -> "Share":
        content, written_ms = event.content, event.origin_server_ts
        by = content.get("by")
        if not isinstance(by, str) or by not in _STRENGTH:
            return cls(asked=_names(content.get("asked")), written_ms=written_ms)
        return cls(by, also=_names(content.get("also")), written_ms=written_ms)

    def content(self) -> Dict[str, Any]:
        if self.by is None:
            return {"asked": sorted(self.asked)} if self.asked else {}
        return {"by": self.by, **({"also": sorted(self.also)} if self.also else {})}

    def plus(self, new: "Share") -> "Share":
        """This share with ``new`` on top: the stronger reason, every name."""
        if self.by is None or new.by is None:
            return new
        return Share(
            max(self.by, new.by, key=_STRENGTH.__getitem__), self.also | new.also
        )

    def without(self, person: str) -> "Share":
        return attr.evolve(self, also=self.also - {person})


ENDED = Share()


@attr.s(auto_attribs=True, frozen=True)
class StudentRoom:
    """A student's analytics room as it is now."""

    room_id: str
    student: str
    #: Whether the student is still in it. Nobody can act for one who is not.
    present: bool
    #: The language it is for, or "" when the room does not say.
    language: str
    records: Mapping[str, Share]


def counts_as_course(state: Mapping[Tuple[str, str], Any]) -> bool:
    """What a course is for sharing, given a room's create and plan events: a
    space with a plan event, emptied or not, as students share with it still.
    (``moderation.courses.is_course`` asks for a plan that can be used.) With
    its create event purged, None, a room counts too: it is gone, so nobody
    runs it, and all that is left is to end what names it."""
    if not {(EventTypes.Create, ""), (COURSE_PLAN_TYPE, "")} <= state.keys():
        return False
    create = state[EventTypes.Create, ""]
    return create is None or create.content.get("type") == SPACE


#: The record a change leaves, given the one there is; None for no record.
Decide = Callable[[Optional[Share]], Awaitable[Optional[Share]]]


class CourseShare:
    def __init__(self, api: Any, managed: Any, admins: Any) -> None:
        """``managed`` is the managed-account store and ``admins`` says who
        runs a course (``student_invitations``)."""
        self._api = api
        self._managed = managed
        self._admins = admins
        self.store = CourseShareStore(api._hs)
        self._main = api._hs.get_datastores().main
        self._events = api._hs.get_event_creation_handler()
        self._locks = api._hs.get_worker_locks_handler()
        api.register_third_party_rules_callbacks(
            check_event_allowed=self.check_event_allowed
        )

    async def check_event_allowed(
        self, event: Any, _state: Mapping[Tuple[str, str], Any]
    ) -> Tuple[bool, Optional[dict]]:
        return event.type != COURSE_SHARE or is_module_write(), None

    # -- what starts a share -------------------------------------------------

    async def allowed(
        self, course: str, room_id: str, student: str, also: Iterable[str] = ()
    ) -> bool:
        """The student tapped Allow. False when they are not in the course."""
        return await self._start(
            course, room_id, student, Share(ALLOWED, frozenset(also))
        )

    async def joined(self, course: str, room_id: str, student: str) -> bool:
        """The student's app shares with a course that requires it, on joining
        or on making the room. False when they are not in the course."""
        return await self._start(course, room_id, student, Share(JOINED))

    def managed_later(self, course: str, *students: str) -> None:
        self._api.run_as_background_process(
            "pangea_course_share_managed", self._managed_each, course, students
        )

    async def _managed_each(self, course: str, students: Iterable[str]) -> None:
        """One at a time: a course made Protected manages its whole class at
        once."""
        for student in students:
            await self.managed(course, student)

    async def managed(self, course: str, student: str) -> None:
        """A Protected course manages the student: they share with it without a
        step in their app. Never raises: a failure is reported, and the next
        start or rejoin retries it."""
        try:
            room_id = await self._room_for(course, student)
            if room_id is not None:
                await self._start(course, room_id, student, Share(MANAGED))
        except Exception as error:
            report_failure(
                "course share",
                error,
                step=_failed_step(error),
                room=course,
                user=student,
            )

    async def member_joined(self, course: str, member: Any) -> None:
        """Someone below admin joined the course: when it requires sharing,
        they share, if they have a room for its language. One an admin code or
        a teacher invitation let in is about to be its admin."""
        student = member.state_key
        state = await self._api.get_room_state(course, [(COURSE_SETTINGS, "")])
        settings = state.get((COURSE_SETTINGS, ""))
        if settings is None or settings.content.get(REQUIRE_ANALYTICS) is not True:
            return
        via, _ = await how_joined(self._main, member)
        if via == VIA_INSTRUCTOR:
            return
        room_id = await self._room_for(course, student)
        if room_id is None:
            return
        with self._refusals(room_id, student):
            await self._start(
                course,
                room_id,
                student,
                Share(JOINED),
                since_ms=member.origin_server_ts,
            )

    # -- requests ------------------------------------------------------------

    async def ask(self, course: str, student: str, admin: str) -> str:
        """The course's ``admin`` asks for the student's analytics:
        ``REQUESTED``, or why there is nothing to wait for."""
        if student in await self.admins(course) or (
            await self._membership(course, student) != JOIN
        ):
            return NOT_A_STUDENT
        room_id = await self._room_for(course, student)
        if room_id is None:
            return NO_ROOM
        if await is_blocked_by_room_admin(self._api, room_id, admin):
            # As their knock is refused: the student hears nothing of it.
            return REFUSED

        async def decide(current: Optional[Share]) -> Optional[Share]:
            share = current or ENDED
            if share.by is not None or await self._membership(course, student) != JOIN:
                return current
            return attr.evolve(share, asked=share.asked | {admin})

        records = await self._update(room_id, student, course, decide)
        share = records.get(course, ENDED)
        if share.by is not None:
            return SHARED
        if admin not in share.asked:
            # They left the course, or their own room, meanwhile.
            return NOT_A_STUDENT
        await self._knock(course, room_id, admin)
        return REQUESTED

    async def _knock(self, course: str, room_id: str, admin: str) -> None:
        """The same request as an older app shows it, a knock naming the
        course. There is one for each person, so only when they have none
        waiting and are not in the room; a refused one changes nothing."""
        if await self._membership(room_id, admin) not in (None, LEAVE):
            return
        with self._refusals(room_id, admin), _step(KNOCK):
            await set_membership(
                self._api,
                admin,
                admin,
                room_id,
                KNOCK,
                {"reason": course},
                ratelimit=False,
            )

    async def has_asked(self, course: str, room_id: str, person: str) -> bool:
        """Whether an Allow for the course may name them: on its record, or
        knocking for it, which is all an older dashboard sends."""
        state = await self._api.get_room_state(room_id, [(EventTypes.Member, person)])
        if knocks_for(state.get((EventTypes.Member, person))) == course:
            return True
        room = await self._room(room_id)
        return (
            room is not None
            and person in room.records.get(course, ENDED).asked
            and await self.is_admin(course, person)
        )

    async def denied(self, course: str, room_id: str, student: str) -> bool:
        """The student tapped Deny: every request for the course goes, and
        nothing they share changes. False for a room that is not theirs."""
        room = await self._room(room_id)
        if room is None or room.student != student:
            return False
        await self._clear_asked(room, course)
        state = await self._api.get_room_state(room_id, [(EventTypes.Member, None)])
        for (_, person), member in sorted(state.items()):
            if knocks_for(member) == course:
                with module_write():
                    await set_membership(
                        self._api,
                        student,
                        person,
                        room_id,
                        LEAVE,
                        ratelimit=False,
                        by_server=True,
                    )
        return True

    async def knock_denied(
        self, course: str, room_id: str, student: str, denied_ms: int
    ) -> None:
        """An older app's Deny: the student removed a knock for the course."""
        room = await self._room(room_id)
        if room is not None and room.student == student:
            with self._refusals(room_id, student):
                await self._clear_asked(room, course, denied_ms)

    async def _clear_asked(
        self, room: StudentRoom, course: str, denied_ms: Optional[int] = None
    ) -> None:
        """``denied_ms`` is when they said no, if that is being caught up
        with: a request written later is a new one."""

        async def decide(current: Optional[Share]) -> Optional[Share]:
            if current is None or (
                denied_ms is not None and current.written_ms > denied_ms
            ):
                return current
            return attr.evolve(current, asked=frozenset())

        # With no request there is nothing to write, not even the records of a
        # room from before there were any: a Deny must share nothing.
        if room.records.get(course, ENDED).asked:
            await self._update(room.room_id, room.student, course, decide)

    # -- what ends a share ---------------------------------------------------

    async def member_left(self, course: str, student: str, left_ms: int) -> None:
        """The student left the course themselves: their share with it ends,
        unless they are back and have shared again since."""

        async def decide(current: Optional[Share]) -> Optional[Share]:
            if current is not None and current.written_ms > left_ms:
                if await self._membership(course, student) == JOIN:
                    return current
            return ENDED

        await self._end(course, student, decide)

    async def graduated(self, course: str, student: str, graduated_ms: int) -> None:
        """The student graduated from the Protected course: what being managed
        shared ends. What they allowed themselves stays, and so does a share
        their app made since, on a graduation run again."""

        async def decide(current: Optional[Share]) -> Optional[Share]:
            if await self._manages(course, student):
                return current
            if current is not None and (
                current.by in (None, ALLOWED)
                or (current.by == JOINED and current.written_ms > graduated_ms)
            ):
                return current
            return ENDED

        await self._end(course, student, decide, managed_until_now=course)

    async def course_deleted(self, course: str, people: FrozenSet[str]) -> None:
        """The course is gone, and with it who ran it: ``people`` were ever in
        it. Every student's share with it ends, and in a student's room each
        of the others is judged by what the student still shares, so nobody
        keeps a place because of this course."""
        here: Dict[str, List[str]] = {}
        for person in sorted(people):
            for room_id in await self._analytics_rooms(person):
                here.setdefault(room_id, []).append(person)
        for room_id, present in sorted(here.items()):
            room = await self._room(room_id)
            if room is None or room.student not in people:
                continue
            with self._refusals(room_id, room.student):
                await self._update(room_id, room.student, course, _ended)
            for person in present:
                await self._settle(room_id, person)

    async def _start(
        self,
        course: str,
        room_id: str,
        student: str,
        share: Share,
        since_ms: Optional[int] = None,
    ) -> bool:
        """Whether the student now shares with the course. ``since_ms`` is when
        what starts it happened, if that is being caught up with: a record
        written later already knows better, unless it is only a request."""

        async def decide(current: Optional[Share]) -> Optional[Share]:
            if current is not None and since_ms is not None and not current.asked:
                if current.written_ms > since_ms:
                    return current
            if share.by == MANAGED and not await self._manages(course, student):
                return current
            if current is None or current.by is None:
                # Read under the lock: an Allow that races the student's leave
                # must not bring the share back.
                if await self._membership(course, student) != JOIN:
                    return current
                return share
            return current.plus(share)

        records = await self._update(room_id, student, course, decide)
        return course in records and records[course].by is not None

    async def _end(
        self,
        course: str,
        student: str,
        decide: Decide,
        managed_until_now: Optional[str] = None,
    ) -> None:
        """In every room of the student's holding the course's record, and in
        the one for its language even with none: whoever is there then leaves,
        and nothing reads them being there as a share."""
        rooms = set(await self.store.rooms(course, student))
        language = await self._language(course)
        if language is not None:
            profiles = await self._main.get_profile_data_for_users([student])
            rooms.update(profile_analytics_rooms(profiles.get(student), language))
        for room_id in sorted(rooms):
            with self._refusals(room_id, student):
                await self._update(
                    room_id,
                    student,
                    course,
                    decide,
                    managed_until_now=managed_until_now,
                )

    # -- the record ----------------------------------------------------------

    async def _update(
        self,
        room_id: str,
        student: str,
        course: str,
        decide: Decide,
        *,
        was_admin: WasAdmin = None,
        managed_until_now: Optional[str] = None,
    ) -> Mapping[str, Share]:
        """The only writer. Under the room's lock, across processes: read the
        records again, add those missing from before there were any, apply
        ``decide`` to ``course``'s, and send what changed as one batch, so a
        restart never leaves half of them. Returns the room's records."""
        async with self._locks.acquire_lock(_LOCK, room_id):
            room = await self._room(room_id)
            if room is None or room.student != student or not room.present:
                logger.info("No course share to write in %s", room_id)
                return room.records if room is not None else {}
            changes: Dict[str, Share] = {}
            if not room.records:
                changes = await self._unrecorded(room, was_admin, managed_until_now)
            current = changes.get(course, room.records.get(course))
            wanted = await decide(current)
            if wanted is not None and wanted != current:
                changes[course] = wanted
            if changes:
                await self._send(room, changes)
            return {**room.records, **changes}

    async def _send(self, room: StudentRoom, changes: Mapping[str, Share]) -> None:
        # The server asks, as the student: a suspended student's records are
        # still written.
        requester = create_requester(
            room.student, authenticated_entity=self._api.server_name
        )
        # The room's newest event, named here: left out, Synapse looks it up
        # through a method only the main process's store has, and both the
        # follower and the analytics forwarder run on a worker.
        newest = (await self._main.get_prev_events_for_room(room.room_id))[0]
        with module_write(), _step(RECORD):
            await self._events.create_and_send_new_client_events(
                requester,
                room.room_id,
                newest,
                [
                    {
                        "type": COURSE_SHARE,
                        "room_id": room.room_id,
                        "sender": room.student,
                        "state_key": course,
                        "content": share.content(),
                    }
                    for course, share in sorted(changes.items())
                ],
                ratelimit=False,
            )
        for course, share in sorted(changes.items()):
            logger.info(
                "Course share of %s in %s: %s",
                course,
                room.room_id,
                share.by or ("asked" if share.asked else "ended"),
            )

    async def _unrecorded(
        self, room: StudentRoom, was_admin: WasAdmin, managed_until_now: Optional[str]
    ) -> Dict[str, Share]:
        """The records of a room from before there were any: for each course
        the student is in that teaches its language, whether an admin of the
        course is in the room, or has the student's own invitation to it, and
        how they were let in."""
        state = await self._api.get_room_state(
            room.room_id, [(EventTypes.Member, None)]
        )
        members = {
            user: event
            for (_, user), event in state.items()
            if user != room.student
            and (
                event.content.get("membership") == JOIN
                or (
                    event.content.get("membership") == INVITE
                    and event.sender == room.student
                )
            )
        }
        found: Dict[str, Share] = {}
        for course in await self._of_type(
            await self._main.get_rooms_for_user(room.student), SPACE
        ):
            language = await self._language(course)
            if language is None or not _same_language(language, room.language):
                continue
            admins = [
                user
                for user in members
                if (course, user) == was_admin or await self.is_admin(course, user)
            ]
            allowed = [
                user
                for user in admins
                if await self._let_in_by_allow(room, members[user])
            ]
            managed = course == managed_until_now or (
                await self._manages(course, room.student)
            )
            if admins or managed:
                by = MANAGED if managed and not allowed else ALLOWED
                found[course] = Share(by)
        return found

    async def _let_in_by_allow(self, room: StudentRoom, event: Any) -> bool:
        """Whether the member event is, or follows from, an invite the
        student's Allow sent before the record existed."""
        for _ in range(_MAX_PRIOR):
            if event is None or event.content.get("membership") != JOIN:
                break
            event = await prior_member(self._main, event)
        return (
            event is not None
            and event.content.get("membership") == INVITE
            and event.sender == room.student
            and event.content.get(ALLOWED_BY_STUDENT) is True
        )

    # -- who is in the room --------------------------------------------------

    async def standing_changed(
        self, course: str, person: str, was_admin: bool = False
    ) -> None:
        """``person`` may have become or stopped being the course's admin. An
        admin now: in every student's room. Anyone else: only the rooms they
        are in can have changed, those an admin's place or a name on the
        course's record explains."""
        if await self.is_admin(course, person):
            # Removed while this runs, they still prove the shares here.
            for room_id in await self._course_rooms(course):
                await self._settle(room_id, person, (course, person))
            return
        for room_id in await self._analytics_rooms(person):
            room = await self._room(room_id)
            if room is None or room.student == person:
                continue
            share = room.records.get(course, ENDED)
            known = was_admin and await self._membership(course, room.student)
            if known or person in share.also:
                await self._settle(
                    room_id, person, (course, person) if was_admin else None
                )

    async def record_changed(
        self, course: str, room_id: str, names: Iterable[str]
    ) -> None:
        """A record was written or ended: ``names`` are on it, or were."""
        for person in sorted({*await self.admins(course), *names}):
            await self._settle(room_id, person)

    async def _settle(
        self, room_id: str, person: str, was_admin: WasAdmin = None
    ) -> None:
        with self._refusals(room_id, person):
            await self.settle(room_id, person, was_admin)

    async def settle(
        self, room_id: str, person: str, was_admin: WasAdmin = None
    ) -> None:
        """Put ``person`` in the room, or out of it, as the records say now:
        an admin of a course the student shares with, or someone an Allow
        named who is still in that course. A name comes off once its person is
        an admin, whose place follows their role, or has left the course."""
        before = await self._membership(room_id, person)
        room = await self._room(room_id)
        if room is None or person == room.student or not self._api.is_mine(person):
            return
        records = room.records
        if not records:
            records = await self._update(
                room_id, room.student, "", _unchanged, was_admin=was_admin
            )
        belongs = False
        for course, share in records.items():
            if share.by is None:
                continue
            admin = await self.is_admin(course, person)
            also = person in share.also
            if also and (admin or await self._membership(course, person) != JOIN):
                await self._forget(room, course, person)
                also = False
            belongs = belongs or admin or also
        membership = await self._membership(room_id, person)
        if membership != before:
            # They came or went meanwhile: judge again by who is there now.
            await self.settle(room_id, person, was_admin)
        elif belongs and membership != JOIN:
            await self._let_in(room, person, invited=membership == INVITE)
        elif not belongs and membership in (JOIN, INVITE):
            await self._put_out(room_id, person)

    async def _forget(self, room: StudentRoom, course: str, person: str) -> None:
        async def decide(current: Optional[Share]) -> Optional[Share]:
            return current.without(person) if current is not None else None

        await self._update(room.room_id, room.student, course, decide)

    async def _let_in(self, room: StudentRoom, person: str, invited: bool) -> None:
        if not invited:
            if not room.present:
                logger.info("The student is not in %s to let anyone in", room.room_id)
                return
            await ensure_analytics_invite_push_rule(self._api, person)
            with module_write(), _step(INVITE):
                await set_membership(
                    self._api,
                    room.student,
                    person,
                    room.room_id,
                    INVITE,
                    {**named(VIA_SHARE), "reason": ANALYTICS_INVITE_REASON},
                    ratelimit=False,
                    by_server=True,
                )
        with _step(JOIN):
            await server_initiated_join(
                self._api, room.room_id, person, ratelimit=False, by_server=True
            )
        logger.info("Course share: %s joined %s", person, room.room_id)

    async def _put_out(self, room_id: str, person: str) -> None:
        with module_write(), _step(LEAVE):
            await set_membership(
                self._api,
                person,
                person,
                room_id,
                LEAVE,
                ratelimit=False,
                by_server=True,
            )
        logger.info("Course share: %s left %s", person, room_id)

    @contextmanager
    def _refusals(self, room_id: str, person: str) -> Iterator[None]:
        """What Synapse refuses for this person or room for good is reported
        and passed over. Anything else is raised, to be tried again."""
        try:
            yield
        except SynapseError as error:
            if error.code >= 500 or error.code == 429:
                raise
            report_failure(
                "course share",
                error,
                step=_failed_step(error),
                room=room_id,
                user=person,
            )

    # -- reads ---------------------------------------------------------------

    async def is_admin(self, course: str, person: str) -> bool:
        return await self.has_admin_level(course, person) and (
            await self._is_member(course, person)
        )

    async def admins(self, course: str) -> FrozenSet[str]:
        """The course's admins: joined, local, not a bot, and named at admin
        (``named_admins``)."""
        return frozenset(
            [
                person
                for person in await self._admins.named(course)
                if await self._is_member(course, person)
            ]
        )

    async def has_admin_level(self, course: str, person: str) -> bool:
        return person in await self._admins.named(course)

    async def _is_member(self, course: str, person: str) -> bool:
        return (
            self._api.is_mine(person)
            and not is_probable_bot_user_id(person)
            and await self._membership(course, person) == JOIN
        )

    async def is_analytics_room(self, room_id: str) -> bool:
        return bool(await self._of_type([room_id], ANALYTICS_ROOM_TYPE))

    async def is_course(self, room_id: str) -> bool:
        # Its type is cached, so most rooms cost no state read.
        return bool(await self._of_type([room_id], SPACE)) and counts_as_course(
            await self._api.get_room_state(
                room_id, [(EventTypes.Create, ""), (COURSE_PLAN_TYPE, "")]
            )
        )

    async def _room(self, room_id: str) -> Optional[StudentRoom]:
        """The analytics room, or None for any other room. A record the
        student did not send is no record."""
        state = await self._api.get_room_state(
            room_id, [(EventTypes.Create, ""), (COURSE_SHARE, None)]
        )
        create = state.get((EventTypes.Create, ""))
        if create is None or create.content.get("type") != ANALYTICS_ROOM_TYPE:
            return None
        language = create.content.get("lang_code") or create.content.get("langCode")
        return StudentRoom(
            room_id=room_id,
            student=create.sender,
            present=await self._membership(room_id, create.sender) == JOIN,
            language=language if isinstance(language, str) else "",
            records={
                course: Share.read(event)
                for (kind, course), event in state.items()
                if kind == COURSE_SHARE and event.sender == create.sender
            },
        )

    async def _membership(self, room_id: str, person: str) -> Optional[str]:
        membership, _ = await self._main.get_local_current_membership_for_user_in_room(
            person, room_id
        )
        return membership

    async def _analytics_rooms(self, person: str) -> List[str]:
        """Those they are in or invited to, their own included."""
        memberships = await self._main.get_rooms_for_local_user_where_membership_is(
            person, (JOIN, INVITE)
        )
        return await self._of_type(
            (m.room_id for m in memberships), ANALYTICS_ROOM_TYPE
        )

    async def _of_type(self, room_ids: Iterable[str], kind: str) -> List[str]:
        types = await self._main.bulk_get_room_type(set(room_ids))
        return sorted(room_id for room_id, found in types.items() if found == kind)

    async def _language(self, course: str) -> Optional[str]:
        """The language the course teaches, "" when its plan does not say, or
        None for a space with no plan or an emptied one."""
        state = await self._api.get_room_state(course, [(COURSE_PLAN_TYPE, "")])
        if not is_course(state):
            return None
        return course_language(state[(COURSE_PLAN_TYPE, "")].content)

    async def _manages(self, course: str, student: str) -> bool:
        managing = await self._managed.managing_courses([student])
        return course in managing.get(student, []) and bool(
            await self._admins.is_protected(course)
        )

    async def _room_for(self, course: str, student: str) -> Optional[str]:
        """The student's own analytics room for the course's language, as
        their profile names it; None when there is none to share yet."""
        language = await self._language(course)
        if not language:
            # Every analytics room the student has would match, and sharing
            # other languages is not the agreement.
            logger.warning("Course share: no course language in %s", course)
            return None
        profiles = await self._main.get_profile_data_for_users([student])
        for room_id in profile_analytics_rooms(profiles.get(student), language):
            room = await self._room(room_id)
            if room is not None and room.student == student:
                return room_id
            # A profile can name a room copied from another account.
            logger.warning("Course share: %s is not its student's room", room_id)
        return None

    async def _course_rooms(self, course: str) -> List[str]:
        """The analytics room of every student of the course, and any other
        holding its record: a student removed from it, or made a co-teacher."""
        rooms: Set[str] = set(await self.store.rooms(course))
        language = await self._language(course)
        if language is not None:
            admins = await self.admins(course)
            students = [
                user
                for user in await self._main.get_users_in_room(course)
                if user not in admins
                and self._api.is_mine(user)
                and not is_probable_bot_user_id(user)
            ]
            profiles = await self._main.get_profile_data_for_users(students)
            for student in students:
                rooms.update(profile_analytics_rooms(profiles.get(student), language))
        return sorted(rooms)


async def _unchanged(current: Optional[Share]) -> Optional[Share]:
    return current


async def _ended(current: Optional[Share]) -> Optional[Share]:
    return ENDED if current is not None else None


def knocks_for(member: Any) -> Optional[str]:
    """The course a member event asks for, if it is a knock that names one."""
    if member is None or member.content.get("membership") != KNOCK:
        return None
    course = member.content.get("reason")
    return course if isinstance(course, str) else None


def _same_language(course: str, room: str) -> bool:
    """One that cannot be told counts for every room."""
    return not course or not room or primary_subtag(course) == primary_subtag(room)
