"""Protected courses (pangeachat/.github#799): the ``pangea.course_management``
event, the rules that keep a Protected course private and ``knock``, and the
records and ledger rows its memberships write. The controls are enforced in
``controls.py``."""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from synapse_pangea_chat.joined_via import (
    JOINED_VIA,
    VIA_CLAIM,
    VIA_INSTRUCTOR,
    is_module_write,
)
from synapse_pangea_chat.student_invitations.claim import now_ms
from synapse_pangea_chat.student_invitations.events import SYSTEM
from synapse_pangea_chat.student_invitations.managed_events import (
    BANNED,
    LEFT,
    REJOINED,
    REMOVED,
    VIA_INVITE,
    VIA_REQUEST,
    VIA_UNKNOWN,
    VIAS,
)
from synapse_pangea_chat.student_invitations.report import report_failure
from synapse_pangea_chat.student_invitations.store import (
    MANAGED,
    StudentInvitationStore,
)

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.student_invitations.protected"
)

COURSE_MANAGEMENT = "pangea.course_management"
MEDIA = "media"
CONTROLS = ("other_courses", "dms", "calls", MEDIA)
# Outside the course: off until turned on. Inside it: on until turned off.
DEFAULTS = {"outside": False, "in_course": True}
# Images and videos (pangeachat/admin-dash#524) are on in both groups when the
# key is missing, so a course Protected before the switches keeps them on.
ON_WHEN_MISSING = frozenset({MEDIA})
# What a course made Protected from now on starts with, where the request
# does not say (``protected_api._wanted``).
PROTECTED_START = {("outside", MEDIA): False, ("in_course", MEDIA): True}
KNOCK = "knock"
# A Protected course always shares its students' analytics with its admins:
# joining it is the agreement, as with the course toggle, and a managed student
# is never asked (pangeachat/.github#799, owner 2026-12-02).
COURSE_SETTINGS = "pangea.course_settings"
REQUIRE_ANALYTICS = "require_analytics_access"
StateMap = Mapping[Tuple[str, str], Any]
_ALLOW: Tuple[bool, Optional[dict]] = (True, None)
_REFUSE: Tuple[bool, Optional[dict]] = (False, None)
# How many profile changes back a member event is followed to its join.
_MAX_PRIOR = 20


def management(content: Any) -> Dict[str, Any]:
    """The event's content as the module reads it: each control a boolean,
    its default where missing or malformed."""
    content = content if isinstance(content, Mapping) else {}
    view: Dict[str, Any] = {"protected": content.get("protected") is True}
    for group, default in DEFAULTS.items():
        given = content.get(group)
        given = given if isinstance(given, Mapping) else {}
        view[group] = {
            name: (
                given[name]
                if isinstance(given.get(name), bool)
                else name in ON_WHEN_MISSING or default
            )
            for name in CONTROLS
        }
    return view


def is_protected(state: StateMap) -> bool:
    event = state.get((COURSE_MANAGEMENT, ""))
    return event is not None and management(event.content)["protected"]


async def protected_since(main: Any, event: Optional[Any]) -> Optional[int]:
    """When the course became Protected, from its current management
    ``event``: the oldest of the unbroken run of Protected events it replaced
    (protection is one-way). None when it is not Protected. A replaced event
    that cannot be read ends the walk early, a later time: more members are
    asked, none is managed without asking."""
    since = None
    while event is not None and management(event.content)["protected"]:
        since = event.origin_server_ts
        prior_id = event.unsigned.get("replaces_state")
        if not isinstance(prior_id, str):
            break
        event = await main.get_event(prior_id, allow_none=True)
    return since


class ProtectedRules:
    """Refuses, before an event is stored: a ``pangea.course_management``
    event that turns protection off, even the module's; one, or a
    ``joined_via`` mark, the module did not write; the redaction of a ``pangea.course_management`` event; and in a
    Protected course, a join rule other than ``knock``, course settings that
    stop requiring analytics access, redacting either of them and listing it
    in the room directory; and a managed student leaving the course that
    manages them (``_kept_in``).

    ``store`` and ``admins`` are needed only for the leave rule: without them
    (tests of the other rules) no leave is refused."""

    def __init__(
        self,
        api: Any,
        store: Optional[StudentInvitationStore] = None,
        admins: Any = None,
    ) -> None:
        self._main = api._hs.get_datastores().main
        self._store = store
        self._admins = admins
        api.register_third_party_rules_callbacks(
            check_event_allowed=self.check_event_allowed,
            check_visibility_can_be_modified=self.check_visibility_can_be_modified,
        )

    async def check_event_allowed(
        self, event: Any, state: StateMap
    ) -> Tuple[bool, Optional[dict]]:
        if (
            event.type == COURSE_MANAGEMENT
            and is_protected(state)
            and not management(event.content)["protected"]
        ):
            # One-way, whoever writes it: a stale write from another process
            # never turns protection off.
            return _REFUSE
        if event.type == COURSE_SETTINGS and event.get_state_key() == "":
            if is_protected(state) and event.content.get(REQUIRE_ANALYTICS) is not True:
                return _REFUSE
        if event.type == COURSE_MANAGEMENT and management(event.content)["protected"]:
            # Nor is a course Protected while it does not require analytics
            # access: the setting is written first, so a change between the
            # two leaves the course as it was rather than half Protected.
            settings = state.get((COURSE_SETTINGS, ""))
            if settings is None or settings.content.get(REQUIRE_ANALYTICS) is not True:
                return _REFUSE
        if is_module_write():
            return _ALLOW
        if event.type == COURSE_MANAGEMENT:
            return _REFUSE
        if event.type == "m.room.member" and JOINED_VIA in event.content:
            return _REFUSE
        if (
            event.type == "m.room.member"
            and event.content.get("membership") == "leave"
            and event.sender == event.state_key
            and is_protected(state)
        ):
            current = state.get(("m.room.member", event.state_key))
            if (
                current is not None
                and current.content.get("membership") == "join"
                and await self._kept_in(event.room_id, event.state_key)
            ):
                return _REFUSE
        if event.type == "m.room.join_rules" and event.get_state_key() == "":
            if is_protected(state) and event.content.get("join_rule") != KNOCK:
                return _REFUSE
        if event.type == "m.room.redaction" and event.redacts:
            target = await self._main.get_event(
                event.redacts, allow_none=True, allow_rejected=True
            )
            # The state events that make a course Protected and keep it knock.
            kept = {COURSE_MANAGEMENT}
            if is_protected(state):
                kept.update(("m.room.join_rules", COURSE_SETTINGS))
            if target is not None and target.type in kept:
                return _REFUSE
        return _ALLOW

    async def _kept_in(self, room_id: str, user_id: str) -> bool:
        """Whether this member may not leave the course on their own: they
        are managed by it, not graduated, not its admin, and their account is
        not being deleted (Synapse marks it deactivated before parting it from
        its rooms, and deleting the account is how a student ends management).
        Pangea support takes a student out by removing them, which this does
        not cover (managed-accounts.instructions.md). A failed read raises,
        and Synapse refuses the event: an unconfirmed leave is refused."""
        if self._store is None or self._admins is None:
            return False
        record = await self._store.managed_record(user_id, room_id)
        if record is None or record["status"] != MANAGED:
            return False
        if await self._main.get_user_deactivated_status(user_id):
            return False
        return not await self._admins.is_course_admin(room_id, user_id)

    async def check_visibility_can_be_modified(
        self, room_id: str, state: StateMap, new_visibility: str
    ) -> bool:
        return new_visibility != "public" or not is_protected(state)


async def prior_member(main: Any, event: Any) -> Optional[Any]:
    """The member event this one replaced, with its own ``prev_content``."""
    prior_id = event.unsigned.get("replaces_state")
    if not isinstance(prior_id, str):
        return None
    return await main.get_event(prior_id, allow_none=True, get_prev_content=True)


async def invite_behind(main: Any, member: Any) -> Optional[Any]:
    """The invite this member event's membership follows: the event itself
    for an invite, the one before the join otherwise (past any profile
    changes). None when there is none."""
    current = member
    for _ in range(_MAX_PRIOR):
        if current.content.get("membership") != "join":
            break
        current = await prior_member(main, current)
        if current is None:
            return None
    return current if current.content.get("membership") == "invite" else None


async def how_joined(main: Any, member: Any) -> Tuple[str, int]:
    """How, and when, the member of this join event joined: the module path
    named in the join or in the invitation it follows, else an approved
    request (an invitation after a knock) or another invitation. A profile
    change is followed back to the join itself."""
    join = member
    for _ in range(_MAX_PRIOR):
        via = join.content.get(JOINED_VIA)
        if via in VIAS:
            return str(via), join.origin_server_ts
        prior = await prior_member(main, join)
        membership = prior.content.get("membership") if prior is not None else None
        if membership != "join":
            break
        join = prior
    if prior is None or membership != "invite":
        return VIA_UNKNOWN, join.origin_server_ts
    via = prior.content.get(JOINED_VIA)
    if via not in VIAS:
        before = prior.unsigned.get("prev_content") or {}
        via = VIA_REQUEST if before.get("membership") == KNOCK else VIA_INVITE
    return str(via), join.origin_server_ts


class ManagedMembership:
    """The ``on_new_event`` callback for member events of a Protected course.
    Never raises into event persistence: a failure is retried once, then
    reported. ``regained(room_id, user_id)`` gives a graduate managed again by a new
    join back what graduation took, and shares the student's analytics, run
    whenever a join starts management; ``share`` alone on a rejoin."""

    def __init__(
        self,
        api: Any,
        store: StudentInvitationStore,
        unmanaged: Any,
        regained: Callable[[str, str], None],
        share: Callable[[str, str], None] = lambda _room, _user: None,
        levels_changed: Callable[[Any], None] = lambda _event: None,
        member_joined: Callable[[str, str], None] = lambda _room, _user: None,
    ) -> None:
        self._main = api._hs.get_datastores().main
        self._store = store
        # (room_id, user_id) -> whether this member is never managed here.
        self._unmanaged = unmanaged
        self._regained = regained
        # Shares a managed student's analytics with the course's admins
        # (``managed_analytics.py``); a rejoin shares again, as access may
        # have been taken back while they were away.
        self._share = share
        # Shares the managed students' analytics with an admin added later
        # (``ManagedAnalyticsShare.levels_changed``).
        self._levels_changed = levels_changed
        # Shares them with an admin raised while only invited, who is a
        # course admin only once joined (``ManagedAnalyticsShare.member_joined``).
        self._member_joined = member_joined

    async def on_new_event(self, event: Any, state: StateMap) -> None:
        if not is_protected(state):
            return
        if event.type == "m.room.power_levels" and event.get_state_key() == "":
            self._levels_changed(event)
            return
        if event.type != "m.room.member" or not isinstance(event.state_key, str):
            return
        for attempt in (1, 2):
            try:
                await self._on_member(event)
                return
            except Exception as error:
                if attempt == 2:
                    report_failure(
                        "protected course membership record",
                        error,
                        room=event.room_id,
                    )

    async def _on_member(self, event: Any) -> None:
        room_id, user_id = event.room_id, event.state_key
        membership = event.content.get("membership")
        prior = await prior_member(self._main, event)
        before = prior.content.get("membership") if prior is not None else None
        if membership == "join" and before != "join":
            self._member_joined(room_id, user_id)
            record = await self._store.managed_record(user_id, room_id)
            # Managed before this join: a rejoin, however they came back. A
            # claim's own record is written after its join.
            if (
                record is not None
                and record["status"] == MANAGED
                and record["created_at_ms"] < event.origin_server_ts
            ):
                await self._store.record_managed(
                    room_id, REJOINED, user_id, now_ms(), user_id=user_id
                )
                self._share(room_id, user_id)
                return
            via, _ = await how_joined(self._main, event)
            if via in (VIA_CLAIM, VIA_INSTRUCTOR):
                # A claim manages them in its own transaction, and gives a
                # graduate back what graduation took (``StudentClaims``).
                return
            if await self._unmanaged(room_id, user_id):
                return
            if await self._store.start_managed(
                room_id,
                user_id,
                actor=SYSTEM,
                via=via,
                joined_at_ms=event.origin_server_ts,
                now_ms=now_ms(),
            ):
                logger.info("Managed record started in %s by a join", room_id)
                self._regained(room_id, user_id)
            return
        if membership == "ban" and before != "ban":
            action = BANNED
        elif membership == "leave" and before == "join":
            action = LEFT if event.sender == user_id else REMOVED
        else:
            return
        await self._store.record_managed(
            room_id, action, event.sender, now_ms(), user_id=user_id
        )
