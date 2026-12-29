"""The readable name of the room an incident happened in, for the Safety page.

A course admin cannot read `!abc:server`. So each incident snapshots a label
when it is written, like the rest of the row:

- the room's `m.room.name`, when it has a non-empty one;
- otherwise, for a direct chat - a room with exactly two joined members, the
  subject and one other - "Direct chat with <the other member's display
  name>", falling back to their Matrix ID when they have no display name;
- otherwise None, and the page shows what it has.

**Who was in a private chat.** A room with no usable `m.room.name` is a
private chat: nobody named it, so its name cannot tell a teacher whose chat it
was, and a teacher is not a member who could look later. For such a room the
snapshot also carries the Matrix ids of its joined members at that position,
the subject first and then the rest in id order, at most `MAX_MEMBERS` of
them, with the full count beside the list so a cut list never reads as the
whole room. A named room (a class chat, an activity session) carries None:
only its name is shown. None also means "not read" - a failed read, a room
with no events, a legacy row - never "nobody was there".

Read at the incident's stream position, from the room's state after its last
event at or before it, with state events as sent - the same anchoring the
course lookup uses - so a rename or a departure after the incident does not
rewrite the label, and the backfill reads the name each legacy incident had.

**Best effort, unlike the courses.** A label that cannot be read is None and
a WARNING, never a failed write: the record and the safety decision around it
must not wait on a display string. The courses decide who sees an incident;
the name only helps them read it.
"""

from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Tuple

import attr

from synapse_pangea_chat.moderation.compat import reraise_if_cancelled
from synapse_pangea_chat.moderation.log_safety import error_site, scrubbing_logger

logger = scrubbing_logger("synapse.modules.synapse_pangea_chat.moderation.room_names")

NAME_EVENT_TYPE = "m.room.name"
MEMBER_EVENT_TYPE = "m.room.member"
JOIN = "join"

#: The most member ids a private chat's snapshot keeps. A private chat is a
#: direct chat or a small group; past this the count says how many more.
MAX_MEMBERS = 20

#: `(event_type, state_key) -> event` for the room's name and its members.
NameState = Mapping[Tuple[str, str], Any]

#: `(room_id, position) -> NameState`; `{}` when the room had no events yet.
NameStateReader = Callable[[str, int], Awaitable[NameState]]


@attr.s(auto_attribs=True, frozen=True, slots=True)
class RoomSnapshot:
    """What an incident records about its room. Every field None: not read."""

    name: Optional[str] = None
    #: A private chat's joined members, capped; None for a named room.
    members: Optional[Tuple[str, ...]] = None
    #: How many were joined; None exactly when `members` is.
    member_count: Optional[int] = None


def _room_name(state: NameState) -> Optional[str]:
    name_event = state.get((NAME_EVENT_TYPE, ""))
    if name_event is None:
        return None
    content = getattr(name_event, "content", None)
    name = content.get("name") if isinstance(content, Mapping) else None
    return name if isinstance(name, str) and name.strip() else None


def _joined(state: NameState) -> Dict[str, Mapping[str, Any]]:
    joined: Dict[str, Mapping[str, Any]] = {}
    for (event_type, state_key), event in state.items():
        if event_type != MEMBER_EVENT_TYPE:
            continue
        content = getattr(event, "content", None)
        if isinstance(content, Mapping) and content.get("membership") == JOIN:
            joined[state_key] = content
    return joined


def snapshot_from_state(state: NameState, subject_id: Optional[str]) -> RoomSnapshot:
    """The rules above, over one room's state."""
    name = label_from_state(state, subject_id)
    if _room_name(state) is not None:
        return RoomSnapshot(name=name)
    joined = sorted(_joined(state))
    if not joined:
        # No members read: not recorded, never "nobody".
        return RoomSnapshot(name=name)
    if subject_id in joined:
        joined.remove(subject_id)
        joined.insert(0, subject_id)
    return RoomSnapshot(
        name=name, members=tuple(joined[:MAX_MEMBERS]), member_count=len(joined)
    )


def label_from_state(state: NameState, subject_id: Optional[str]) -> Optional[str]:
    """The name rule above, over one room's state."""
    name = _room_name(state)
    if name is not None:
        return name
    joined = _joined(state)
    if subject_id is None or subject_id not in joined or len(joined) != 2:
        return None
    other_id = next(user for user in joined if user != subject_id)
    display = joined[other_id].get("displayname")
    if not isinstance(display, str) or not display.strip():
        display = other_id
    return f"Direct chat with {display}"


class RoomNames:
    def __init__(
        self, *, read_state: NameStateReader, current_position: Callable[[], int]
    ) -> None:
        self._read_state = read_state
        self._current_position = current_position

    @classmethod
    def from_homeserver(cls, homeserver: Any) -> "RoomNames":
        store = homeserver.get_datastores().main
        return cls(
            read_state=_state_at_position(homeserver),
            current_position=lambda: int(store.get_room_max_stream_ordering()),
        )

    async def label(
        self, room_id: str, subject_id: Optional[str], position: Optional[int]
    ) -> Optional[str]:
        """The label at `position` (now, when None), or None."""
        return (await self.snapshot(room_id, subject_id, position)).name

    async def snapshot(
        self, room_id: str, subject_id: Optional[str], position: Optional[int]
    ) -> RoomSnapshot:
        """The snapshot at `position` (now, when None); all None when it
        cannot be read. Never raises other than to let a cancellation past."""
        try:
            at = self._current_position() if position is None else position
            return snapshot_from_state(await self._read_state(room_id, at), subject_id)
        except Exception as exc:
            reraise_if_cancelled(exc)
            # silent-ok: a label is best effort, see the module docstring.
            logger.warning(
                "safety incident room name unreadable for %s at %s (%s)",
                room_id,
                error_site(exc),
                type(exc).__name__,
            )
            return RoomSnapshot()


def _state_at_position(homeserver: Any) -> NameStateReader:
    async def _read(room_id: str, position: int) -> NameState:
        from synapse.storage.databases.main.events_worker import (
            EventRedactBehaviour,
        )
        from synapse.types import RoomStreamToken
        from synapse.types.state import StateFilter

        store = homeserver.get_datastores().main
        last = await store.get_last_event_id_in_room_before_stream_ordering(
            room_id, RoomStreamToken(stream=position)
        )
        if last is None:
            return {}
        controller = homeserver.get_storage_controllers().state

        async def _load(state_filter: Any) -> NameState:
            ids = await controller.get_state_ids_for_event(last, state_filter)
            events = await store.get_events(
                list(ids.values()), redact_behaviour=EventRedactBehaviour.as_is
            )
            return {
                key: events[event_id]
                for key, event_id in ids.items()
                if event_id in events
            }

        named = await _load(StateFilter.from_types([(NAME_EVENT_TYPE, "")]))
        if _room_name(named) is not None:
            return named
        # No usable name: a private chat, whose members are its label and
        # its participants.
        return await _load(StateFilter.from_types([(MEMBER_EVENT_TYPE, None)]))

    return _read
