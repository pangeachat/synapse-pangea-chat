"""The facts from which the handler works out what would help this user next:
``next_step_facts`` in the request.

Facts as the homeserver has them, and no rule about them: the engagement code
owns the rules. Nothing is stored, and of messages only the times are read.

A part that cannot be read in full is left out and named in ``unread``, because
part of a list would read as all of it. The user is answered either way.
"""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple

from synapse.api.constants import EventTypes, Membership
from synapse.module_api import ModuleApi
from synapse.storage.database import make_in_list_sql_clause
from synapse.storage.engines import PostgresEngine
from synapse.util.frozenutils import unfreeze

from synapse_pangea_chat.activity_session_previews.get_activity_session_previews import (
    has_valid_via,
)
from synapse_pangea_chat.analytics_forward.consent import (
    COURSE_PLAN_TYPE,
    COURSE_ROOM_TYPE,
)
from synapse_pangea_chat.bot_user_ids import is_probable_bot_user_id
from synapse_pangea_chat.moderation.compat import reraise_if_cancelled
from synapse_pangea_chat.support_bot.history import edited_id
from synapse_pangea_chat.support_bot.keys import SUGGESTED_KEY, THANKED_KEY

#: Of one query. A user is waiting, and the chat server must not be held up.
QUERY_TIMEOUT_MS = 250

#: More than this is not read at all.
MAX_ROOMS = 1000
MAX_MEMBERS = 5000
#: How far back in the chat a suggestion or thanks is looked for, in Support's
#: messages.
MAX_SUGGESTED_MESSAGES = 1000

ACTIVITY_PLAN_TYPE = "pangea.activity_plan"
ACTIVITY_ROLES_TYPE = "pangea.activity_roles"
_JOURNEY_TYPE = "pangea.journey_checklist"
_PARENT_TYPE = "m.space.parent"
_CHILD_TYPE = "m.space.child"

_COURSE_STATE = (
    EventTypes.Create,
    EventTypes.PowerLevels,
    COURSE_PLAN_TYPE,
    "pangea.teacher_mode",
)
_ACTIVITY_STATE = (
    EventTypes.Create,
    ACTIVITY_ROLES_TYPE,
    ACTIVITY_PLAN_TYPE,
    "pangea.orchestrator_awarded_goals",
)

#: Called with the part that could not be read and why.
Unread = Callable[[str, BaseException], None]
#: Of one room, by type and state key.
_State = Dict[Tuple[str, str], Dict[str, Any]]


class NotReadError(Exception):
    """There is too much to read, or it took too long."""


class NextStepFacts:
    def __init__(self, api: ModuleApi) -> None:
        self._api = api
        self._main: Any = api._hs.get_datastores().main

    async def suggested_steps(self, room_id: str, support_user_id: str) -> List[str]:
        """The steps the bot already suggested in this chat, oldest first."""
        sent = await self._sent(room_id, support_user_id)
        named = [content.get(SUGGESTED_KEY) for _, content in sent]
        return list(dict.fromkeys(step for step in named if isinstance(step, str)))

    async def already_thanked(
        self, room_id: str, support_user_id: str, leave_out: Optional[str] = None
    ) -> bool:
        """Whether a reply in this chat, as it reads now, thanked the user for
        feedback. ``leave_out``: a reply that is about to be written again."""
        sent = await self._sent(room_id, support_user_id)
        gone = {leave_out} | {edited_id(content) for _, content in sent}
        return any(
            content.get(THANKED_KEY) is True and event_id not in gone
            for event_id, content in sent
        )

    async def _sent(
        self, room_id: str, support_user_id: str
    ) -> List[Tuple[str, Mapping[str, Any]]]:
        """Support's messages still in the chat and what they hold, oldest first."""
        rows = await self._query(
            "SELECT e.event_id, j.json FROM events e JOIN event_json j ON j.event_id = e.event_id "
            "WHERE e.room_id = ? AND e.sender = ? AND e.type = 'm.room.message' "
            # A removed message keeps its stored content for some days.
            "AND NOT EXISTS (SELECT 1 FROM redactions r WHERE r.redacts = e.event_id) "
            "ORDER BY e.stream_ordering DESC LIMIT ?",
            (room_id, support_user_id, MAX_SUGGESTED_MESSAGES),
        )
        return [
            (event_id, _mapping(json.loads(raw).get("content")))
            for event_id, raw in reversed(rows)
        ]

    async def read(self, user_id: str, unread: Unread) -> Dict[str, Any]:
        facts: Dict[str, Any] = {}
        # Whether the user is on the team's list of educators is for the CMS to say,
        # and it has no such question yet. Without an answer the handler suggests
        # nothing.
        missing: List[str] = ["educator_list"]

        def failed(part: str, error: BaseException) -> None:
            reraise_if_cancelled(error)
            missing.append(part)
            unread(part, error)

        parts: Dict[str, Callable[[str], Awaitable[Any]]] = {
            "account": self._account,
            "profile": self._profile,
            "journey": self._journey,
            "pushers": self._pushers,
            "rooms": self._rooms,
        }
        for part, read in parts.items():
            try:
                facts[part] = await read(user_id)
            except Exception as e:
                failed(part, e)
        if "rooms" in facts:
            courses = [r["room_id"] for r in facts["rooms"] if r["kind"] == "course"]
            try:
                facts["course_sessions"] = await self._course_sessions(user_id, courses)
            except Exception as e:
                failed("course_sessions", e)
        else:
            missing.append("course_sessions")
        facts["unread"] = missing
        return facts

    async def _account(self, user_id: str) -> Dict[str, Any]:
        user = await self._main.get_user_by_id(user_id)
        if user is None:
            raise NotReadError("no such account")
        return {
            # Kept in seconds.
            "creation_ts": user.creation_ts * 1000,
            "deactivated": bool(user.is_deactivated),
            "admin": bool(user.is_admin),
            "user_type": user.user_type,
        }

    async def _profile(self, user_id: str) -> Dict[str, Any]:
        profile = _mapping(await self._account_data(user_id, "profile"))
        role = _mapping(profile.get("user_settings")).get("self_identified_role")
        return {"self_identified_role": role if isinstance(role, str) else None}

    async def _journey(self, user_id: str) -> Any:
        return unfreeze(await self._account_data(user_id, _JOURNEY_TYPE))

    async def _account_data(self, user_id: str, data_type: str) -> Any:
        return await self._api.account_data_manager.get_global(user_id, data_type)

    async def _pushers(self, user_id: str) -> List[Dict[str, str]]:
        return [
            {"kind": pusher.kind, "app_id": pusher.app_id}
            for pusher in await self._main.get_pushers_by_user_id(user_id)
            if pusher.enabled
        ]

    async def _rooms(self, user_id: str) -> List[Dict[str, Any]]:
        """Every course and activity room the user is in now."""
        found = await self._query(
            "SELECT DISTINCT c.room_id FROM local_current_membership m "
            "JOIN current_state_events c ON c.room_id = m.room_id "
            "WHERE m.user_id = ? AND m.membership = ? "
            "AND c.type IN (?, ?) AND c.state_key = '' LIMIT ?",
            (
                user_id,
                Membership.JOIN,
                COURSE_PLAN_TYPE,
                ACTIVITY_PLAN_TYPE,
                MAX_ROOMS + 1,
            ),
        )
        state = await self._state(
            _all([row[0] for row in found], MAX_ROOMS),
            {*_COURSE_STATE, *_ACTIVITY_STATE, EventTypes.Name, _PARENT_TYPE},
        )
        kinds = {room_id: _kind(events) for room_id, events in state.items()}
        kinds = {room_id: kind for room_id, kind in kinds.items() if kind}
        members = await self._members(kinds)
        times = await self._message_times(
            [room_id for room_id, kind in kinds.items() if kind == "activity"]
        )
        rooms = []
        for room_id, kind in sorted(kinds.items()):
            events = state[room_id]
            create = _content(events, EventTypes.Create)
            name = _content(events, EventTypes.Name).get("name")
            room = {
                "room_id": room_id,
                "kind": kind,
                # As the create event has it: the first version has no field.
                "room_version": create.get("room_version", "1"),
                "name": name if isinstance(name, str) else None,
                "parent_course_room_id": next(
                    (p for p in _parents(events) if kinds.get(p) == "course"), None
                ),
                "members": members.get(room_id, []),
                "state": [
                    _trimmed(events[(kept, "")])
                    for kept in (_COURSE_STATE if kind == "course" else _ACTIVITY_STATE)
                    if (kept, "") in events
                ],
            }
            if kind == "activity":
                room["messages"] = _newest(user_id, times.get(room_id, {}))
            rooms.append(room)
        return rooms

    async def _course_sessions(
        self, user_id: str, courses: List[str]
    ) -> List[Dict[str, Any]]:
        """The activity rooms of these courses that the user is not in. A
        room is a course's when each names the other."""
        listed = await self._state(courses, {_CHILD_TYPE}, every_key=True)
        children = {
            child
            for events in listed.values()
            for (_, child), event in events.items()
            if has_valid_via(event["content"])
        }
        state = await self._state(
            _all(sorted(children - set(courses)), MAX_ROOMS),
            {ACTIVITY_PLAN_TYPE, ACTIVITY_ROLES_TYPE, _PARENT_TYPE},
        )
        owners: Dict[str, str] = {}
        for room_id, events in state.items():
            if _content(events, ACTIVITY_PLAN_TYPE):
                for course in _parents(events):
                    link = listed.get(course, {}).get((_CHILD_TYPE, room_id))
                    if link is not None and has_valid_via(link["content"]):
                        owners[room_id] = course
                        break
        members = await self._members(owners)
        return [
            {
                "course_room_id": course,
                "room_id": room_id,
                "activity_id": _content(state[room_id], ACTIVITY_PLAN_TYPE).get(
                    "activity_id"
                ),
                "members": members.get(room_id, []),
                "roles": _content(state[room_id], ACTIVITY_ROLES_TYPE),
            }
            for room_id, course in sorted(owners.items())
            if user_id not in members.get(room_id, [])
        ]

    async def _state(
        self, room_ids: List[str], types: Any, *, every_key: bool = False
    ) -> Dict[str, _State]:
        """Each room's current state of these types: with an empty state key,
        and the parents, unless every key is asked for."""
        state: Dict[str, _State] = {}
        keys = (
            "" if every_key else f" AND (c.state_key = '' OR c.type = '{_PARENT_TYPE}')"
        )
        for room_id, kind, key, raw in await self._in_rooms(
            "SELECT c.room_id, c.type, c.state_key, j.json FROM current_state_events c "
            "JOIN event_json j ON j.event_id = c.event_id WHERE {rooms} AND {types}"
            + keys,
            "c.room_id",
            room_ids,
            types=sorted(types),
        ):
            event = json.loads(raw)
            event["content"] = dict(_mapping(event.get("content")))
            state.setdefault(room_id, {})[(kind, key)] = event
        return state

    async def _members(self, room_ids: Any) -> Dict[str, List[str]]:
        rows = await self._in_rooms(
            "SELECT room_id, state_key FROM current_state_events WHERE {rooms} "
            "AND type = 'm.room.member' AND membership = 'join' "
            f"LIMIT {MAX_MEMBERS + 1}",
            "room_id",
            list(room_ids),
        )
        members: Dict[str, List[str]] = {}
        for room_id, member in sorted(_all(rows, MAX_MEMBERS)):
            members.setdefault(room_id, []).append(member)
        return members

    async def _message_times(self, room_ids: List[str]) -> Dict[str, Dict[str, int]]:
        """When each person last wrote in each room."""
        times: Dict[str, Dict[str, int]] = {}
        for room_id, sender, at in await self._in_rooms(
            "SELECT room_id, sender, MAX(origin_server_ts) FROM events "
            "WHERE {rooms} AND type = 'm.room.message' GROUP BY room_id, sender",
            "room_id",
            room_ids,
        ):
            times.setdefault(room_id, {})[sender] = at
        return times

    async def _in_rooms(
        self,
        sql: str,
        column: str,
        room_ids: List[str],
        types: Optional[List[str]] = None,
    ) -> List[Tuple[Any, ...]]:
        if not room_ids:
            return []
        engine = self._main.db_pool.engine
        rooms, args = make_in_list_sql_clause(engine, column, room_ids)
        clauses = {"rooms": rooms}
        if types is not None:
            clauses["types"], more = make_in_list_sql_clause(engine, "c.type", types)
            args = [*args, *more]
        return await self._query(sql.format(**clauses), tuple(args))

    async def _query(self, sql: str, args: Tuple[Any, ...]) -> List[Tuple[Any, ...]]:
        engine = self._main.db_pool.engine

        def read(txn: Any) -> List[Tuple[Any, ...]]:
            if isinstance(engine, PostgresEngine):
                txn.execute(f"SET LOCAL statement_timeout = {QUERY_TIMEOUT_MS}")
            try:
                txn.execute(sql, args)
            except engine.module.OperationalError as e:
                # Synapse runs a query that failed like this again, which would
                # spend the time limit several times over.
                raise NotReadError(type(e).__name__) from None
            rows: List[Tuple[Any, ...]] = txn.fetchall()
            return rows

        rows: List[Tuple[Any, ...]] = await self._main.db_pool.runInteraction(
            "pangea_support_bot_next_step", read
        )
        return rows


def _all(found: List[Any], most: int) -> List[Any]:
    if len(found) > most:
        raise NotReadError(f"more than {most}")
    return found


def _kind(events: _State) -> Optional[str]:
    if _content(events, COURSE_PLAN_TYPE):
        is_space = _content(events, EventTypes.Create).get("type") == COURSE_ROOM_TYPE
        return "course" if is_space else None
    return "activity" if _content(events, ACTIVITY_PLAN_TYPE) else None


def _content(events: _State, kind: str) -> Dict[str, Any]:
    event = events.get((kind, ""))
    content: Dict[str, Any] = {} if event is None else event["content"]
    return content


def _parents(events: _State) -> List[str]:
    return sorted(
        parent
        for (kind, parent), event in events.items()
        if kind == _PARENT_TYPE and has_valid_via(event["content"])
    )


def _trimmed(event: Dict[str, Any]) -> Dict[str, Any]:
    content = event["content"]
    if event["type"] == ACTIVITY_PLAN_TYPE:
        # An old room holds its whole activity.
        content = {"activity_id": content.get("activity_id")}
    return {
        "type": event["type"],
        "state_key": event["state_key"],
        "sender": event["sender"],
        "origin_server_ts": event["origin_server_ts"],
        "content": content,
    }


def _newest(user_id: str, times: Dict[str, int]) -> Dict[str, Optional[int]]:
    newest: Dict[str, Optional[int]] = {"mine": None, "person": None, "bot": None}
    for sender, at in times.items():
        who = (
            "mine"
            if sender == user_id
            else "bot" if is_probable_bot_user_id(sender) else "person"
        )
        newest[who] = max(at, newest[who] or 0)
    return newest


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}
