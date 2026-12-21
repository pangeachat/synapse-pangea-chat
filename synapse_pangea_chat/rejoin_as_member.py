"""A role does not survive leaving a course: whoever comes back is a Member
until someone makes them more (owner, 2026-12-21).

Matrix keeps a member's entry in a room's power levels after they leave or
are removed, and nothing in this module drops it there, so a course admin
(100) or owner (150) who came back through the class code, an invitation or
Browse used to get the old role back with the join. On such a return the
member's entry is lowered to what the join itself grants: 100 when the join,
or the invitation it accepts, names the module's instructor path (an admin
code or a teacher invitation), otherwise the course's default. Nobody is ever
raised here, and a first join is never touched, so a course's creator, a
claimant and an admin code's first user keep what they were given.

The change is sent by the returning member when they may change power levels
(a member may always lower their own entry); one below that, at 50 say, is
lowered by the course's strongest joined local member who may. A teacher is
lowered only by herself, through the room's own checks and not as a module
write, so the only-teacher rule (``delete_user.only_teacher_leave``) judges
every one and still refuses to lower a course's only teacher: that role is
kept and the refusal reported.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Mapping, Optional, Tuple

from synapse.api.constants import EventTypes
from synapse.api.errors import SynapseError
from synapse.events import EventBase
from synapse.module_api import ModuleApi
from synapse.util.async_helpers import Linearizer
from synapse.util.duration import Duration

from synapse_pangea_chat.bot_user_ids import is_probable_bot_user_id
from synapse_pangea_chat.course_default_chats.course_default_chats import (
    wait_out_rate_limits,
)
from synapse_pangea_chat.course_member_emails.members import COURSE_ADMIN_POWER_LEVEL
from synapse_pangea_chat.delete_user.only_teacher import ONLY_TEACHER_ERRCODE
from synapse_pangea_chat.joined_via import JOINED_VIA, VIA_INSTRUCTOR
from synapse_pangea_chat.moderation.courses import is_course
from synapse_pangea_chat.public_courses.select_state_sender import (
    required_power_for_state_event,
    select_state_sender,
)
from synapse_pangea_chat.sentry_capture import capture_exception, capture_message

logger = logging.getLogger("synapse.module.synapse_pangea_chat.rejoin_as_member")

JOIN = "join"
INVITE = "invite"
KNOCK = "knock"
GONE = ("leave", "ban")


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _content(state: Mapping[Any, Any], key: Tuple[str, str]) -> Mapping[str, Any]:
    event = state.get(key)
    content = getattr(event, "content", None)
    return content if isinstance(content, Mapping) else {}


def raised_entry(power: Mapping[str, Any], user_id: str) -> Optional[int]:
    """``user_id``'s own entry in the power levels when it is above the room's
    default, the only case a return can have left a role behind; None
    otherwise."""
    users = power.get("users")
    if not isinstance(users, Mapping) or user_id not in users:
        return None
    default = _as_int(power.get("users_default"), 0)
    level = _as_int(users[user_id], default)
    return level if level > default else None


def lowered_power_levels(
    power: Mapping[str, Any], user_id: str, instructor: bool
) -> Optional[Dict[str, Any]]:
    """The power levels with ``user_id`` lowered to what the join grants:
    100 on the instructor path, else the default (the entry removed). Every
    other key and user is kept as read. None when the entry is already at or
    below that, so nothing is written: nobody is raised here."""
    level = raised_entry(power, user_id)
    default = _as_int(power.get("users_default"), 0)
    grant = COURSE_ADMIN_POWER_LEVEL if instructor else default
    if level is None or level <= grant:
        return None
    users = dict(power["users"])
    if grant == default:
        del users[user_id]
    else:
        users[user_id] = grant
    lowered = dict(power)
    lowered["users"] = users
    return lowered


async def rejoin_via(store: Any, join: EventBase) -> Tuple[bool, bool]:
    """Whether ``join`` brings back someone who had left, been removed or been
    banned, read back through the invitations and requests to join that led
    to it, and whether the join or the invitation it accepts names the
    module's instructor path. A join that follows a join is a profile
    change, not a return. History that cannot be read raises: a role is
    neither kept nor taken on a guess. The walk ends only on an answer: each step is one earlier
    membership event, and requests to join are rate-limited."""
    instructor = join.content.get(JOINED_VIA) == VIA_INSTRUCTOR
    prior_id = join.unsigned.get("replaces_state")
    accepted = True
    while True:
        if not isinstance(prior_id, str):
            return False, instructor
        prior = await store.get_event(prior_id, allow_none=True)
        if prior is None:
            raise RuntimeError(f"rejoin_as_member could not read {prior_id}")
        membership = prior.content.get("membership")
        if membership in GONE:
            return True, instructor
        if membership not in (INVITE, KNOCK):
            return False, instructor
        if membership == INVITE and accepted:
            instructor = instructor or prior.content.get(JOINED_VIA) == VIA_INSTRUCTOR
        accepted = False
        prior_id = prior.unsigned.get("replaces_state")


class RejoinAsMember:
    """The hook and the write. Registered once, on the main process."""

    def __init__(self, api: ModuleApi):
        self._api = api
        self._store = api._hs.get_datastores().main
        self._clock = api._hs.get_clock()
        # The power levels are a whole-event read-modify-write: two members
        # returning to one course at once must not each drop the other's
        # change.
        self._room_locks = Linearizer("rejoin_as_member", clock=self._clock)
        api.register_third_party_rules_callbacks(on_new_event=self.on_new_event)

    async def on_new_event(
        self, event: EventBase, state: Mapping[Any, EventBase]
    ) -> None:
        """Awaited inline for every event, so the common case is decided from
        the event and the state Synapse passes, with no read: a class joining
        fires this once per student. Only a local person joining a course
        while holding an entry above its default goes on, in the
        background, to the read back through their membership.

        The old role is live from the join until the write lands, usually well
        under a second, and a profile change of hers inside that window keeps
        it. An admin who raises a returning member before they accept an
        invitation (or an admin code used while an earlier invitation waits)
        sees that lowered at the join, as the join grants nothing: raise them
        again after. All accepted (owner, no machinery for rare cases)."""
        try:
            if (
                event.type != EventTypes.Member
                or not event.is_state()
                or event.content.get("membership") != JOIN
            ):
                return
            # A course as the only-teacher rule reads one (a course plan), so
            # the role it keeps for a course's only teacher is never lowered
            # where it does not look.
            if not is_course(state):
                return
            user_id = event.state_key
            if (
                not isinstance(user_id, str)
                or not self._api.is_mine(user_id)
                or is_probable_bot_user_id(user_id)
            ):
                return
            power = _content(state, (EventTypes.PowerLevels, ""))
            level = raised_entry(power, user_id)
            if level is None:
                return
            self._clock.call_later(
                Duration(milliseconds=0),
                self._api.run_as_background_process,
                "rejoin_as_member",
                self.lower_returning_member,
                event,
                level,
            )
        except Exception as e:
            # A failure here must never reject or delay the join itself.
            logger.warning(
                "rejoin_as_member hook failed for %s in %s",
                event.event_id,
                event.room_id,
                exc_info=True,
            )
            capture_exception(e)

    async def lower_returning_member(self, join: EventBase, seen: int) -> None:
        """Lower the member of ``join`` to what it grants, when it brings them
        back; ``seen`` is their entry as the join found it. Answers nothing; a
        failure is logged and reported."""
        room_id, user_id = join.room_id, join.state_key
        try:
            returning, instructor = await rejoin_via(self._store, join)
            if not returning:
                return
            async with self._room_locks.queue(room_id):
                await wait_out_rate_limits(
                    self._clock,
                    lambda: self._lower(join, seen, instructor),
                    "rejoin_as_member",
                )
        except SynapseError as e:
            if e.errcode != ONLY_TEACHER_ERRCODE:
                logger.warning(
                    "rejoin_as_member failed for %s in %s",
                    user_id,
                    room_id,
                    exc_info=True,
                )
                capture_exception(e)
                return
            # A course whose teachers had all gone: keep the role rather
            # than leave it with nobody to run it.
            logger.warning(
                "rejoin_as_member kept %s's role in %s: the course's only teacher",
                user_id,
                room_id,
            )
            capture_message(
                "rejoin_as_member kept a returning member's role: "
                "the course's only teacher",
                level="warning",
                tags={"room_id": room_id},
            )
        except Exception as e:
            logger.warning(
                "rejoin_as_member failed for %s in %s",
                user_id,
                room_id,
                exc_info=True,
            )
            capture_exception(e)

    async def _lower(self, join: EventBase, seen: int, instructor: bool) -> None:
        """One attempt, on the room as it is now, and only for the join that
        asked: a newer membership of hers (left, or back another way) and a
        level set since the join are newer decisions, and stand. Only her
        entry changes."""
        room_id, user_id = join.room_id, join.state_key
        state = await self._api.get_room_state(
            room_id,
            event_filter=[
                (EventTypes.PowerLevels, ""),
                (EventTypes.Member, user_id),
            ],
        )
        member = state.get((EventTypes.Member, user_id))
        power = _content(state, (EventTypes.PowerLevels, ""))
        level = raised_entry(power, user_id)
        if getattr(member, "event_id", None) != join.event_id or level != seen:
            logger.info(
                "rejoin_as_member left %s in %s: changed since the join",
                user_id,
                room_id,
            )
            return
        content = lowered_power_levels(power, user_id, instructor)
        if level is None or content is None:
            logger.info(
                "rejoin_as_member kept %s at %s in %s: what the join grants",
                user_id,
                level,
                room_id,
            )
            return
        required = required_power_for_state_event(dict(power), EventTypes.PowerLevels)
        sender: Optional[str] = user_id
        if level < required:
            if level >= COURSE_ADMIN_POWER_LEVEL:
                # A teacher's role is lowered only by herself, so the
                # only-teacher rule, which judges a sender's own step-down,
                # sees every one.
                raise RuntimeError(
                    f"{user_id} cannot change the power levels of {room_id}"
                )
            sender = await select_state_sender(
                self._api, room_id, EventTypes.PowerLevels
            )
        if sender is None:
            raise RuntimeError(
                f"no joined local member can change the power levels of {room_id}"
            )
        await self._api.create_and_send_event_into_room(
            {
                "type": EventTypes.PowerLevels,
                "room_id": room_id,
                "sender": sender,
                "state_key": "",
                "content": content,
            }
        )
        logger.info(
            "rejoin_as_member lowered %s in %s from %s to %s as %s",
            user_id,
            room_id,
            level,
            content["users"].get(user_id, content.get("users_default", 0)),
            sender,
        )
