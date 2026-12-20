"""What a managed student may do (pangeachat/.github#799, managed-accounts
"What the course admin controls"), answered from their managed records and
each managing course's ``pangea.course_management`` event, and enforced from
Synapse's spam-checker callbacks.

Every managing course must allow an action (the stricter wins); a course's
controls skip the student while they are its admin. A room a course owns
(``moderation.courses``) needs ``other_courses``, to join it and to take part
in it: the module never takes a student out of a course, so one they were
already in keeps them on its roster and refuses what they do there until the
control is on or they graduate. A direct message is a room no course owns
whose joined and invited members are two people, and needs ``dms`` both ways;
a call event needs ``calls`` in any room, both ways in a
direct message and in a course room of two. The admins of every managing course and the configured
always-reachable accounts can always be messaged and called. Sending an
image, video or sticker needs ``media``, for the sender alone: inside a course
in its rooms and in a direct message with a classmate, outside it anywhere
else, except in a room of two with an always-reachable account or a managing
course's admin. A state that
cannot be read raises, and the request fails: never allowed by default.

A managed student's own analytics room (create type ``p.analytics``, made by
the student) is not a chat, though the app links it into every course they
are in and it can look like a direct message: it has its own rule
(``_analytics``), checked before both. The student may always send their
analytics and state there;
the admins of every managing course and the always-reachable accounts may
always be invited and join; teachers of the student's other courses follow
``OTHER_COURSE_TEACHERS_SEE_ANALYTICS``; anyone else is refused, whoever
invites them and however many members the room has. No one may chat or call
there, so the room is never a way around the controls
(pangeachat/synapse-pangea-chat#438).
"""

from __future__ import annotations

import inspect
import logging
from typing import (
    Any,
    Collection,
    Dict,
    Iterable,
    List,
    Literal,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
    cast,
)

from synapse.api.constants import EventTypes
from synapse.api.errors import Codes
from synapse.module_api import NOT_SPAM
from synapse.util.caches.descriptors import CachedFunction, cached

from synapse_pangea_chat.analytics_push_suppression import ANALYTICS_ROOM_TYPE
from synapse_pangea_chat.announcements_entry import (
    is_announcements_alias,
    is_announcements_entry,
)
from synapse_pangea_chat.blocked_join_gate import set_membership
from synapse_pangea_chat.moderation.courses import ChatCourses, is_course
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
from synapse_pangea_chat.student_invitations.store import DECLINED

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.student_invitations.controls"
)

OTHER_COURSES, DMS, CALLS, MEDIA = CONTROLS
OUTSIDE, IN_COURSE = DEFAULTS
# The refusal when a managed party's controls cannot be read.
UNAVAILABLE = "unavailable"
# Who is managed, per user, kept on each process until a write changes it.
MANAGED_CACHE_ENTRIES = 100_000
# Rooms whose analytics owner (or that they have none) is kept.
ANALYTICS_OWNER_CACHE_ENTRIES = 100_000
# A space is a course when it carries a course plan.
COURSE_PLAN = "pangea.course_plan"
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
# The private Synapse method that writes a cache invalidation into the caches
# replication stream inside a given transaction, and the parameters this
# module passes it. Checked at startup (``check_invalidation_stream``) so a
# Synapse upgrade that removes or changes it stops the server instead of
# leaving other processes' caches silently stale.
STREAM_INVALIDATION = "_send_invalidation_to_replication"
STREAM_INVALIDATION_PARAMS = ("txn", "cache_name", "keys")
SYNAPSE_VERIFIED = "1.159.0"
# The reason on the removal after a member declines management.
DECLINED_REASON = "Declined to have the account managed by this Protected course"
# Whether the teachers of a managed student's other courses (ones they were
# already in, which keep them on the roster) may be added to the student's
# analytics room. managed-accounts both keeps "their progress" with those
# teachers and lets "nobody outside the course" invite the student; the owner
# decision is pangeachat/.github#1039. Flip this one value to follow it.
OTHER_COURSE_TEACHERS_SEE_ANALYTICS = True
# The refusal for anyone else in a managed student's analytics room: they are
# outside the student's courses, and the room would be a direct message.
ANALYTICS_OUTSIDER = f"{OUTSIDE}.{DMS}"
# The refusal for another course's teacher while they may not see analytics.
ANALYTICS_OTHER_TEACHER = f"{OUTSIDE}.{OTHER_COURSES}"
ANALYTICS_CALL = f"{OUTSIDE}.{CALLS}"
# The events of a conversation, refused in a managed student's analytics room
# (``analytics_chat``). Not ``m.room.encrypted``: an encrypted room's own
# analytics uploads travel as that.
CHAT_EVENTS = frozenset(
    (
        "m.room.message",
        "m.sticker",
        "m.reaction",
        "m.poll.start",
        "org.matrix.msc3381.poll.start",
    )
)

# What the media control covers: images and videos, as their own message
# types or as a file of an image or video type, and stickers. Not voice
# messages (``m.audio``), which are how students practise speaking.
MEDIA_MSGTYPES = ("m.image", "m.video")
MEDIA_MIMETYPES = ("image/", "video/")
STICKER = "m.sticker"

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
    exempt_inside: bool = False,
) -> Optional[str]:
    """Joining, inviting into, or sending in a room the courses ``owners``
    own: inside a managing course when it owns the room, and always allowed
    in that course's own space. A student already in another course is never
    taken out of it: this refuses what they do there, so that course keeps
    them on its roster.

    A room every owner of which manages the student is never another course
    to a sibling managing course: only its owners' in-course controls apply.
    A room shared with any course that does not manage them stays another
    course to the rest, or a shared room would lift their outside controls.
    A course only asking the student is another course until they accept.

    With ``exempt_inside``, the owners' own in-course controls do not apply;
    only the default-chat sync's entry into its course's Announcements asks
    for it (``Controls._exempt_inside``). Every outside control still does."""
    if not owners:
        return None
    others = [course for course in courses if course.room_id != room_id]
    if exempt_inside:
        others = [course for course in others if course.room_id not in owners]
    mine = {course.room_id for course in courses}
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


def media_in_room(
    courses: Sequence[Managing], owners: Collection[str]
) -> Optional[str]:
    """An image or video in a room the courses ``owners`` own (none: outside
    every course), as ``call_in_room``."""
    return _first(courses, lambda c: c.room_id in owners, MEDIA)


def effective(courses: Sequence[Managing]) -> Dict[str, Dict[str, bool]]:
    active = [course for course in courses if not course.is_admin]
    return {
        group: {name: all(c.controls[group][name] for c in active) for name in CONTROLS}
        for group in DEFAULTS
    }


def _media_content(content: Any) -> bool:
    if not isinstance(content, Mapping):
        return False
    msgtype = content.get("msgtype")
    if msgtype in MEDIA_MSGTYPES:
        return True
    if msgtype != "m.file":
        return False
    info = content.get("info")
    mimetype = info.get("mimetype") if isinstance(info, Mapping) else None
    return isinstance(mimetype, str) and mimetype.lower().startswith(MEDIA_MIMETYPES)


def is_media(event: Any) -> bool:
    """An image, video or sticker, sent or swapped in by an edit. The content
    is read only for a message."""
    if event.type == STICKER:
        return True
    # Not ``m.room.encrypted``: chat moderation (on in staging and production)
    # refuses encryption server-wide, so media never travels encrypted.
    if event.type != "m.room.message" or not isinstance(event.content, Mapping):
        return False
    content = event.content
    return _media_content(content) or _media_content(content.get("m.new_content"))


def is_call(event_type: str) -> bool:
    return event_type.startswith(CALL_PREFIXES)


def analytics_chat(event_type: str) -> Optional[str]:
    """The refusal of a chat or call event in a managed student's analytics
    room, by anyone: the app sends only analytics and state there, and a
    teacher of another course allowed in must not be able to talk with the
    student through it."""
    if is_call(event_type):
        return ANALYTICS_CALL
    return ANALYTICS_OUTSIDER if event_type in CHAT_EVENTS else None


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


def check_invalidation_stream(main: Any) -> None:
    """Raise unless Synapse's datastore still has ``STREAM_INVALIDATION``
    taking ``STREAM_INVALIDATION_PARAMS``."""
    send = getattr(main, STREAM_INVALIDATION, None)
    problem = None
    if not callable(send):
        problem = "is missing"
    else:
        params = tuple(inspect.signature(send).parameters)
        if params[: len(STREAM_INVALIDATION_PARAMS)] != STREAM_INVALIDATION_PARAMS:
            problem = f"takes {params}, not {STREAM_INVALIDATION_PARAMS}"
    if problem is not None:
        raise RuntimeError(
            f"Protected course controls: Synapse's datastore method "
            f"{STREAM_INVALIDATION} {problem}. It was verified against "
            f"matrix-synapse {SYNAPSE_VERIFIED}; without it a managed-record "
            f"write would not reach other processes' caches."
        )


class Controls:
    """The spam-checker callbacks, the caller's status, and removing a
    member who declined management from the course."""

    def __init__(
        self,
        api: Any,
        store: Any,
        admins: Any,
        reachable: Collection[str],
    ) -> None:
        self._api = api
        # Synapse's ``@cached`` needs both on the instance it caches for.
        self.server_name = api.server_name
        self.clock = api._hs.get_clock()
        self._main = api._hs.get_datastores().main
        self._store = store
        self._admins = admins
        self._reachable = frozenset(reachable)
        self._courses = ChatCourses.from_homeserver(api._hs)
        # Whether a Protected course manages a user (``managed_lookup``) is read
        # once per user per process and kept until something changes it:
        # every write to a managed record drops that user, in the write's own
        # transaction, here and on every other process; a change to a
        # course's ``pangea.course_management`` event drops everyone
        # (``on_new_event``). Nothing re-reads it on a timer. An action no
        # managed user is party to never reads anything else of the module's.
        store.watch_managed(self._managed_changed)

    def register(self) -> None:
        check_invalidation_stream(self._main)
        self._api.register_spam_checker_callbacks(
            check_event_for_spam=self.check_event_for_spam,
            user_may_join_room=self.user_may_join_room,
            user_may_invite=self.user_may_invite,
            user_may_send_3pid_invite=self.user_may_send_3pid_invite,
            user_may_create_room=self.user_may_create_room,
        )
        # Every process, so each can be told of another's writes.
        self._api.register_cached_function(self._managed_cache)
        # Runs on every process that sees the event, the persisting one and
        # each worker reading the event stream.
        self._api.register_third_party_rules_callbacks(on_new_event=self.on_new_event)

    # --- who is managed ---

    async def is_managed(self, user_id: str) -> bool:
        """A Protected course manages ``user_id``. Read on first use on each
        process; a failed read raises and is not kept, so the next request
        reads again."""
        return bool(await self._managed_cache(user_id))

    @cached(max_entries=MANAGED_CACHE_ENTRIES)
    async def managed_lookup(self, user_id: str) -> bool:
        rows = await self._store.managing_courses([user_id])
        for room_id in rows.get(user_id, []):
            state = await self._api.get_room_state(room_id, [(COURSE_MANAGEMENT, "")])
            if is_protected(state):
                return True
        return False

    @property
    def _managed_cache(self) -> CachedFunction[Any]:
        # cast: mypy reads Synapse's @cached descriptor as the unbound function.
        return cast(CachedFunction[Any], self.managed_lookup)

    def _managed_changed(self, txn: Any, user_ids: Sequence[str]) -> None:
        """Inside a store transaction that may change whether these users
        are managed: drop them here once it commits and, through Synapse's
        cache stream written in the same transaction, on every other process,
        so the write and the invalidation never land apart."""
        cache = self._managed_cache
        name = f"{cache.__module__}.{cache.__name__}"
        for user_id in sorted(set(user_ids)):
            txn.call_after(cache.invalidate, (user_id,))
            # Private, not ModuleApi.invalidate_cache: that runs its own
            # transaction after this one, so a failure between the two would
            # commit the write and leave other processes' caches stale with
            # nothing to correct them. Checked at startup (register).
            self._main._send_invalidation_to_replication(txn, name, (user_id,))

    async def on_new_event(self, event: Any, state: Any) -> None:
        """A course's ``pangea.course_management`` event changed, so whether
        it is Protected may have: every user is read again. Rare, and cheaper
        than reading who that course has records for. Runs on every worker,
        not only the persisting one: Synapse's replication client
        (replication/tcp/client.py) passes each event-stream row to
        ``Notifier.notify_new_room_events``, which calls ``on_new_event``."""
        if event.type == COURSE_MANAGEMENT:
            self._managed_cache.invalidate_all()

    async def _involves(self, users: Iterable[Optional[str]]) -> bool:
        """Any of ``users`` is managed. A party whose read fails never hides
        another party known to be managed; with none, the failure raises."""
        failure: Optional[Exception] = None
        for user in dict.fromkeys(u for u in users if u):
            try:
                if await self.is_managed(user):
                    return True
            except Exception as error:
                # silent-ok: raised below unless another party is managed
                failure = error
        if failure is not None:
            raise failure
        return False

    async def _in_small_room(self, user_id: str, room_id: str) -> bool:
        """``user_id`` or, in a room of two joined members at most (a DM),
        the other is managed. Synapse's cached joined members, read only when
        ``user_id`` is not known to be managed, so a failed read of them never
        hides a managed sender."""
        failure: Optional[Exception] = None
        try:
            if await self.is_managed(user_id):
                return True
        except Exception as error:
            # silent-ok: raised below unless the other member is managed
            failure = error
        joined = await self._main.get_users_in_room(room_id)
        if len(joined) <= 2 and await self._involves(u for u in joined if u != user_id):
            return True
        if failure is not None:
            raise failure
        return False

    async def _joining(self, user_id: str, room_id: str) -> bool:
        return await self._in_small_room(
            user_id, room_id
        ) or await self._enters_managed_analytics(room_id, (user_id,))

    async def _inviting(self, inviter: str, invitee: str, room_id: str) -> bool:
        return await self._involves(
            [inviter, invitee]
        ) or await self._enters_managed_analytics(room_id, (inviter, invitee))

    async def _sending(self, event: Any) -> bool:
        """Any event in a managed student's analytics room, of any type and
        however many members it has, is judged by the room's rule: a member
        let in before the student was managed must not keep writing there,
        whether analytics, encrypted events or chat."""
        if await self._in_small_room(event.sender, event.room_id):
            return True
        return await self._enters_managed_analytics(event.room_id, (event.sender,))

    async def _inviting_email(self, inviter: str, room_id: str) -> bool:
        return await self._involves([inviter]) or await self._enters_managed_analytics(
            room_id, (inviter,)
        )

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
        records themselves, not the per-process cache. Raises when the
        records cannot be read; the recorder logs it."""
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

    async def _analytics_owner(self, room_id: str) -> Optional[str]:
        """The student whose own analytics room ``room_id`` is (its creator),
        or None for any other room."""
        # cast: mypy reads Synapse's @cached descriptor as the unbound function.
        lookup = cast(CachedFunction[Any], self.analytics_owner_lookup)
        owner: Optional[str] = await lookup(room_id)
        return owner

    # Asked for every event, join and invitation, managed party or not, and
    # the filtered state read below is not cached by Synapse. A room's create
    # event never changes, so the answer is kept with no invalidation.
    @cached(max_entries=ANALYTICS_OWNER_CACHE_ENTRIES)
    async def analytics_owner_lookup(self, room_id: str) -> Optional[str]:
        create = (
            await self._api._hs.get_storage_controllers().state.get_current_state_event(
                room_id, EventTypes.Create, ""
            )
        )
        if create is None or create.content.get("type") != ANALYTICS_ROOM_TYPE:
            return None
        return str(create.sender)

    async def _analytics(self, room_id: str) -> Optional[Tuple[str, List[Managing]]]:
        """The room's owner and their managing courses when it is a managed
        student's own analytics room; None otherwise, and the usual rules
        decide."""
        owner = await self._analytics_owner(room_id)
        if owner is None:
            return None
        courses = (await self.managing([owner])).get(owner)
        return (owner, courses) if courses else None

    async def _enters_managed_analytics(
        self, room_id: str, users: Collection[str]
    ) -> bool:
        """``room_id`` is the own analytics room of a managed student other
        than ``users``: someone joining or being invited into it is party to
        an action of theirs however many members it has, or a member could
        let anyone in."""
        owner = await self._analytics_owner(room_id)
        return owner is not None and owner not in users and await self.is_managed(owner)

    async def _teaches(self, student: str, other: str) -> bool:
        """``other`` is an admin of a course ``student`` is joined to. A
        space without a course plan (a community) is not a course, and its
        admins do not see the student's analytics."""
        shared = set(await self._main.get_rooms_for_user(student)) & set(
            await self._main.get_rooms_for_user(other)
        )
        for room_id in sorted(shared):
            if not await self._admins.is_course_admin(room_id, other):
                continue
            plan = await self._api.get_room_state(room_id, [(COURSE_PLAN, "")])
            if is_course(plan):
                return True
        return False

    async def _analytics_member(
        self, owner: str, courses: Sequence[Managing], other: str
    ) -> Optional[str]:
        """Whether ``other`` may be invited to, join or act in the managed
        ``owner``'s analytics room: the refusing control, or None."""
        if other == owner or all(course.is_admin for course in courses):
            return None
        if await self._always_reachable(courses, other):
            return None
        if await self._teaches(owner, other):
            if OTHER_COURSE_TEACHERS_SEE_ANALYTICS:
                return None
            return ANALYTICS_OTHER_TEACHER
        return ANALYTICS_OUTSIDER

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

    async def _present(
        self,
        managed: Dict[str, List[Managing]],
        room_id: str,
        owners: Collection[str],
        parties: Sequence[str],
        entering: Optional[str] = None,
    ) -> Answer:
        """Each managed party's being in a course room; ``parties`` start
        with the change's sender. ``entering``, the user a membership change
        puts into the room, is spared the owners' in-course controls when the
        change is the default-chat sync's entry into Announcements."""
        ordered, asked = by_requester(parties)
        exempt = entering is not None and await self._exempt_inside(entering, room_id)
        for user_id in ordered:
            if user_id in managed:
                refusal = in_room(
                    managed[user_id],
                    room_id,
                    owners,
                    exempt_inside=exempt and user_id == entering,
                )
                if refusal is not None:
                    return refused(refusal, YOU if user_id == asked else THEM)
        return NOT_SPAM

    async def _exempt_inside(self, user_id: str, room_id: str) -> bool:
        """Whether this change is the default-chat sync putting ``user_id``
        into an Announcements chat: only admins post there, so a managed
        student stays in it while their course's chats are off
        (synapse-pangea-chat#463). The module's own marker names the user and
        the room, and the room carries the client's Announcements alias, the
        mark the sync itself reads. A client's own join never carries it."""
        if not is_announcements_entry(user_id, room_id):
            return False
        # cast: mypy reads Synapse's @cached descriptor as the unbound function.
        aliases: Sequence[str] = await cast(Any, self._main).get_aliases_for_room(
            room_id
        )
        return any(is_announcements_alias(alias) for alias in aliases)

    # --- spam-checker callbacks ---

    async def check_event_for_spam(self, event: Any) -> Answer:
        involved = self._sending(event)
        return await self._guard("send", involved, lambda: self._send(event))

    async def user_may_join_room(
        self, user_id: str, room_id: str, is_invited: bool
    ) -> Answer:
        involved = self._joining(user_id, room_id)
        return await self._guard("join", involved, lambda: self._join(user_id, room_id))

    async def user_may_invite(self, inviter: str, invitee: str, room_id: str) -> Answer:
        return await self._guard(
            "invite",
            self._inviting(inviter, invitee, room_id),
            lambda: self._invite(inviter, invitee, room_id),
        )

    async def user_may_send_3pid_invite(
        self, inviter: str, medium: str, address: str, room_id: str
    ) -> Answer:
        return await self._guard(
            "email invite",
            self._inviting_email(inviter, room_id),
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
        analytics = await self._analytics(room_id)
        if analytics is not None:
            owner, mine = analytics
            # Leaving never opens a channel; refusing it would trap a member.
            if (
                event.type == "m.room.member"
                and event.state_key == sender
                and event.content.get("membership") == "leave"
            ):
                return NOT_SPAM
            refusal = await self._analytics_member(owner, mine, sender)
            if refusal is None and not all(c.is_admin for c in mine):
                refusal = analytics_chat(event.type)
            return refused_for(refusal, owner)
        other = await self._dm_other(room_id, sender)
        managed = await self.managing([sender] + ([other] if other else []))
        if not managed:
            return NOT_SPAM
        owners = await self._owners(room_id)
        decided = await self._send_in(event, other, managed, owners)
        if decided != NOT_SPAM:
            return decided
        media = await self._media(event, other, managed.get(sender), owners)
        return refused_for(media, sender)

    async def _media(
        self,
        event: Any,
        other: Optional[str],
        courses: Optional[List[Managing]],
        owners: Collection[str],
    ) -> Optional[str]:
        """The sender's media control, for an image, video or sticker: in a
        course's rooms its in-course one, in a direct message as the dms
        control reads the other person, elsewhere the outside one; never with
        an always-reachable account or a managing course's admin, as calls."""
        if not courses or not is_media(event):
            return None
        if other is not None and await self._always_reachable(courses, other):
            return None
        if not owners and other is not None:
            return await self._with(courses, other, (MEDIA,))
        return media_in_room(courses, owners)

    async def _send_in(
        self,
        event: Any,
        other: Optional[str],
        managed: Dict[str, List[Managing]],
        owners: Collection[str],
    ) -> Answer:
        """Being in the room, direct messages and calls."""
        sender, room_id = event.sender, event.room_id
        call = is_call(event.type)
        if event.type == "m.room.redaction" and event.redacts:
            target = await self._main.get_event(event.redacts, allow_none=True)
            call = target is not None and is_call(target.type)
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
        analytics = await self._analytics(room_id)
        if analytics is not None:
            owner, mine = analytics
            return refused_for(
                await self._analytics_member(owner, mine, user_id), owner
            )
        other = await self._dm_other(room_id, user_id)
        managed = await self.managing([user_id] + ([other] if other else []))
        if not managed:
            return NOT_SPAM
        owners = await self._owners(room_id)
        if owners:
            return await self._present(
                managed, room_id, owners, [user_id], entering=user_id
            )
        if other is None:
            return NOT_SPAM
        return answer(await self._both_ways(managed, (user_id, other), (DMS,)))

    async def _invite(self, inviter: str, invitee: str, room_id: str) -> Answer:
        analytics = await self._analytics(room_id)
        if analytics is not None:
            # Who may be in the room decides, whoever invites them.
            owner, mine = analytics
            return refused_for(
                await self._analytics_member(owner, mine, invitee), owner
            )
        managed = await self.managing([inviter, invitee])
        if not managed:
            return NOT_SPAM
        owners = await self._owners(room_id)
        if owners:
            return await self._present(
                managed, room_id, owners, [inviter, invitee], entering=invitee
            )
        # In any room no course owns, an invitation between a managed student
        # and someone outside their courses needs the direct-messages control,
        # both ways (managed-accounts: someone outside "cannot message, invite
        # or call the student either"); a classmate needs the in-course one.
        return answer(await self._both_ways(managed, (inviter, invitee), (DMS,)))

    async def _invite_email(self, inviter: str, room_id: str) -> Answer:
        """An email invitation no account answers yet: someone outside."""
        analytics = await self._analytics(room_id)
        if analytics is not None:
            owner, mine = analytics
            outsider = None if all(c.is_admin for c in mine) else ANALYTICS_OUTSIDER
            return refused_for(outsider, owner)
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
        if user_id in managed and creation.get("type") == ANALYTICS_ROOM_TYPE:
            # The student's own new analytics room: its rule, not a DM's.
            mine = managed[user_id]
            for invitee in invites:
                refusal = await self._analytics_member(user_id, mine, invitee)
                if refusal is not None:
                    return refused_for(refusal, user_id)
            if emails and not all(c.is_admin for c in mine):
                return refused_for(ANALYTICS_OUTSIDER, user_id)
            return NOT_SPAM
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

    # --- a declined member ---

    async def remove_from_course(self, user_id: str, course_id: str) -> int:
        """Kick ``user_id`` (not ban) from the rooms of ``course_id`` they are
        joined to, its space last, as a joined admin of each room: a member
        who declined management (``answer``); a later join by code or link
        manages them. Their own analytics room, which the app links into
        their courses, is theirs and is left alone. A chat with no joined
        admin to remove them (one every admin has left) they leave as
        themselves (SYNAPSE-DV); the space itself needs an admin.
        Stops once they are no longer declined. Returns the rooms they were
        removed from; raises on a failure, so a retried decline finishes it."""
        rooms = sorted(await self._main.get_rooms_for_user(user_id))
        removed = 0
        for room_id in sorted(rooms, key=lambda room: room == course_id):
            if course_id not in await self._owners(room_id):
                continue
            if await self._analytics_owner(room_id) == user_id:
                continue
            # Read before each removal: managed again meanwhile (the team, a
            # move) stops it.
            record = await self._store.managed_record(user_id, course_id)
            if record is None or record["status"] != DECLINED:
                break
            remover = await get_inviter_user(self._api, room_id)
            if remover is None and room_id == course_id:
                raise RuntimeError(f"no admin can remove a member from {room_id}")
            await set_membership(
                self._api,
                remover.to_string() if remover is not None else user_id,
                user_id,
                room_id,
                "leave",
                {"reason": DECLINED_REASON},
                ratelimit=False,
            )
            removed += 1
        return removed
