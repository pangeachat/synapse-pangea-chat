from __future__ import annotations

import json
import unittest
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

from synapse.api.constants import EventTypes

from synapse_pangea_chat.activity_session_previews.joinable import (
    read_session_admission,
)
from synapse_pangea_chat.room_preview.admission import (
    is_finished_session,
    read_room_admission,
    someone_can_admit,
)

SERVER = "my.domain.name"
LEARNER = f"@learner:{SERVER}"
PEER = f"@peer:{SERVER}"
TEACHER = f"@teacher:{SERVER}"
BOT = f"@bot:{SERVER}"
REMOTE = "@far:other.server"
SPACE = f"!space:{SERVER}"
OTHER_SPACE = f"!other:{SERVER}"
SESSION = f"!session:{SERVER}"
ROLES = "pangea.activity_roles"


def _api(space_levels: Optional[Dict[str, Dict[str, int]]] = None) -> Any:
    """A module API whose course spaces carry the given users' power."""
    api = MagicMock()
    api.is_mine = lambda user_id: user_id.endswith(f":{SERVER}")

    async def get_room_state(space_id: str, event_filter: Any = None) -> Any:
        power = MagicMock()
        power.content = {"users": (space_levels or {}).get(space_id, {})}
        create = MagicMock()
        create.room_version.msc4289_creator_power_enabled = False
        return {
            (EventTypes.PowerLevels, ""): power,
            (EventTypes.Create, ""): create,
        }

    api.get_room_state = AsyncMock(side_effect=get_room_state)
    return api


def _power(users: Dict[str, int], invite: int = 50) -> Dict[str, Any]:
    return {"content": {"invite": invite, "users_default": 0, "users": users}}


def _store(
    *,
    rule: Optional[str] = "knock_restricted",
    power: Optional[Dict[str, Any]] = None,
    roles: Optional[Dict[str, Any]] = None,
    members: Optional[Dict[str, str]] = None,
    create: Optional[Dict[str, Any]] = None,
) -> Any:
    """A room store answering the state read, then the member read, for
    SESSION."""
    state_rows: List[Any] = []
    if rule is not None:
        state_rows.append(
            (
                SESSION,
                EventTypes.JoinRules,
                json.dumps({"content": {"join_rule": rule}}),
            )
        )
    if power is not None:
        state_rows.append((SESSION, EventTypes.PowerLevels, json.dumps(power)))
    if create is not None:
        state_rows.append((SESSION, EventTypes.Create, json.dumps(create)))
    state_rows.append(
        (
            SESSION,
            ROLES,
            json.dumps({"content": roles or {"roles": {"r1": {"user_id": PEER}}}}),
        )
    )
    store = MagicMock()
    engine_module = MagicMock()
    engine_module.__name__ = "sqlite3"
    store.db_pool.engine.module = engine_module
    store.db_pool.execute = AsyncMock(
        side_effect=[
            state_rows,
            [(SESSION, user, m) for user, m in (members or {PEER: "join"}).items()],
        ]
    )
    return store


class TestSomeoneCanAdmit(unittest.TestCase):
    def test_a_local_member_at_the_invite_level_can(self) -> None:
        self.assertTrue(someone_can_admit({PEER, BOT}, _power({BOT: 50}), None, _api()))

    def test_members_below_the_invite_level_cannot(self) -> None:
        self.assertFalse(someone_can_admit({PEER}, _power({}), None, _api()))

    def test_a_member_with_power_who_left_does_not_count(self) -> None:
        self.assertFalse(
            someone_can_admit({PEER}, _power({TEACHER: 100}), None, _api())
        )

    def test_a_remote_member_with_power_does_not_count(self) -> None:
        self.assertFalse(
            someone_can_admit({REMOTE}, _power({REMOTE: 100}), None, _api())
        )

    def test_without_power_levels_anyone_may_invite(self) -> None:
        self.assertTrue(someone_can_admit({PEER}, None, None, _api()))

    def test_a_creator_of_a_creator_power_room_can(self) -> None:
        create = {"sender": PEER, "content": {"room_version": "12"}}
        self.assertTrue(someone_can_admit({PEER}, _power({}), create, _api()))

    def test_a_creator_of_an_older_room_holds_only_listed_power(self) -> None:
        create = {"sender": PEER, "content": {"room_version": "11"}}
        self.assertFalse(someone_can_admit({PEER}, _power({}), create, _api()))


class TestIsFinishedSession(unittest.TestCase):
    def test_everyone_finished(self) -> None:
        roles = {"roles": {"a": {"user_id": PEER, "finished_at": "2026-12-01"}}}
        self.assertTrue(is_finished_session(roles, {PEER}, BOT))

    def test_one_finished_and_the_other_left(self) -> None:
        roles = {
            "roles": {
                "a": {"user_id": PEER, "finished_at": "2026-12-01"},
                "b": {"user_id": LEARNER},
            }
        }
        self.assertTrue(is_finished_session(roles, {PEER}, BOT))

    def test_one_finished_and_the_other_still_playing(self) -> None:
        roles = {
            "roles": {
                "a": {"user_id": PEER, "finished_at": "2026-12-01"},
                "b": {"user_id": LEARNER},
            }
        }
        self.assertFalse(is_finished_session(roles, {PEER, LEARNER}, BOT))

    def test_only_the_bot_finished(self) -> None:
        roles = {
            "roles": {
                "a": {"user_id": BOT, "finished_at": "2026-12-01"},
                "b": {"user_id": PEER},
            }
        }
        self.assertFalse(is_finished_session(roles, {PEER, BOT}, BOT))

    def test_nobody_finished_or_no_roles(self) -> None:
        self.assertFalse(
            is_finished_session({"roles": {"a": {"user_id": PEER}}}, {PEER}, BOT)
        )
        self.assertFalse(is_finished_session(None, {PEER}, BOT))


class TestUnjoinableSessionIds(unittest.IsolatedAsyncioTestCase):
    async def _hidden(
        self, store: Any, requester: str = LEARNER, api: Any = None
    ) -> Any:
        admission = await read_session_admission(
            {SESSION: [SPACE]}, requester, BOT, api or _api(), store
        )
        return admission.hidden

    async def test_a_session_nobody_can_admit_to_is_hidden(self) -> None:
        self.assertEqual(await self._hidden(_store(power=_power({}))), {SESSION})

    async def test_restricted_is_treated_as_knock_restricted(self) -> None:
        store = _store(rule="restricted", power=_power({}))
        self.assertEqual(await self._hidden(store), {SESSION})

    async def test_a_session_with_an_inviter_present_is_kept(self) -> None:
        store = _store(power=_power({BOT: 50}), members={PEER: "join", BOT: "join"})
        self.assertEqual(await self._hidden(store), set())

    async def test_an_inviter_who_is_only_invited_does_not_count(self) -> None:
        store = _store(power=_power({BOT: 50}), members={PEER: "join", BOT: "invite"})
        self.assertEqual(await self._hidden(store), {SESSION})

    async def test_a_session_that_is_not_restricted_is_kept(self) -> None:
        for rule in ("knock", "invite", "public", None):
            with self.subTest(rule=rule):
                store = _store(rule=rule, power=_power({}))
                self.assertEqual(await self._hidden(store), set())

    async def test_a_member_of_the_session_keeps_it(self) -> None:
        store = _store(power=_power({}))
        self.assertEqual(await self._hidden(store, requester=PEER), set())

    async def test_someone_invited_to_the_session_keeps_it(self) -> None:
        store = _store(power=_power({}), members={PEER: "join", LEARNER: "invite"})
        self.assertEqual(await self._hidden(store), set())

    async def test_a_course_admin_keeps_it(self) -> None:
        api = _api({SPACE: {TEACHER: 100}})
        store = _store(power=_power({}))
        self.assertEqual(await self._hidden(store, TEACHER, api), set())

    async def test_an_admin_of_any_listing_course_keeps_it(self) -> None:
        api = _api({OTHER_SPACE: {TEACHER: 100}})
        admission = await read_session_admission(
            {SESSION: [SPACE, OTHER_SPACE]},
            TEACHER,
            BOT,
            api,
            _store(power=_power({})),
        )
        self.assertEqual(admission.hidden, set())

    async def test_a_course_moderator_is_not_an_admin(self) -> None:
        api = _api({SPACE: {LEARNER: 50}})
        store = _store(power=_power({}))
        self.assertEqual(await self._hidden(store, api=api), {SESSION})

    async def test_a_finished_session_is_kept(self) -> None:
        roles = {"roles": {"r1": {"user_id": PEER, "finished_at": "2026-12-01"}}}
        store = _store(power=_power({}), roles=roles)
        self.assertEqual(await self._hidden(store), set())

    async def test_course_power_is_read_only_for_stuck_sessions(self) -> None:
        api = _api()
        store = _store(power=_power({BOT: 50}), members={BOT: "join"})
        await self._hidden(store, api=api)
        api.get_room_state.assert_not_awaited()

    async def test_no_sessions_reads_nothing(self) -> None:
        store = _store()
        admission = await read_session_admission({}, LEARNER, BOT, _api(), store)
        self.assertEqual(admission, (set(), set()))
        store.db_pool.execute.assert_not_awaited()

    async def test_a_kept_session_is_still_closed(self) -> None:
        """A member, an invitee and a course admin keep the session, and are
        told no new member can join it."""
        cases = (
            (PEER, _api(), {PEER: "join"}),
            (LEARNER, _api(), {PEER: "join", LEARNER: "invite"}),
            (TEACHER, _api({SPACE: {TEACHER: 100}}), {PEER: "join"}),
        )
        for requester, api, members in cases:
            with self.subTest(requester=requester):
                admission = await read_session_admission(
                    {SESSION: [SPACE]},
                    requester,
                    BOT,
                    api,
                    _store(power=_power({}), members=members),
                )
                self.assertEqual(admission, ({SESSION}, set()))


class TestReadRoomAdmission(unittest.IsolatedAsyncioTestCase):
    async def test_a_room_nobody_can_admit_to_is_closed(self) -> None:
        admission = await read_room_admission(
            [SESSION], BOT, _api(), _store(power=_power({}))
        )
        self.assertEqual(admission.closed, {SESSION})
        self.assertEqual(admission.members, {SESSION: {PEER: "join"}})

    async def test_a_room_with_an_inviter_present_is_open(self) -> None:
        store = _store(power=_power({BOT: 50}), members={PEER: "join", BOT: "join"})
        admission = await read_room_admission([SESSION], BOT, _api(), store)
        self.assertEqual(admission.closed, set())

    async def test_a_finished_session_is_not_closed(self) -> None:
        roles = {"roles": {"r1": {"user_id": PEER, "finished_at": "2026-12-01"}}}
        store = _store(power=_power({}), roles=roles)
        admission = await read_room_admission([SESSION], BOT, _api(), store)
        self.assertEqual(admission.closed, set())
