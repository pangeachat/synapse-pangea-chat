"""A role does not survive leaving a course: a member who comes back is
lowered to what the join itself grants (``rejoin_as_member``)."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, Mock, patch

from synapse.api.errors import SynapseError

from synapse_pangea_chat import rejoin_as_member
from synapse_pangea_chat.delete_user.only_teacher import (
    ONLY_TEACHER_ERRCODE,
    ONLY_TEACHER_REASON,
)
from synapse_pangea_chat.joined_via import JOINED_VIA, VIA_CODE, VIA_INSTRUCTOR
from synapse_pangea_chat.rejoin_as_member import (
    RejoinAsMember,
    lowered_power_levels,
    rejoin_via,
)

ROOM = "!course:test"
USER = "@returning:test"
OWNER = "@owner:test"


def _event(
    event_type: str,
    content: Dict[str, Any],
    *,
    state_key: str = USER,
    event_id: str = "$join",
    replaces: Optional[str] = None,
) -> Any:
    unsigned: Dict[str, Any] = {}
    if replaces is not None:
        unsigned["replaces_state"] = replaces
    return SimpleNamespace(
        type=event_type,
        room_id=ROOM,
        event_id=event_id,
        sender=state_key,
        state_key=state_key,
        content=content,
        unsigned=unsigned,
        is_state=lambda: True,
    )


def _member(membership: str, event_id: str, replaces: Optional[str] = None, **extra):
    return _event(
        "m.room.member",
        {"membership": membership, **extra},
        event_id=event_id,
        replaces=replaces,
    )


def _power(users: Dict[str, int], **extra: Any) -> Dict[str, Any]:
    return {
        "users_default": 0,
        "events": {"m.room.power_levels": 100},
        "kick": 50,
        "users": dict(users),
        **extra,
    }


def _state(users: Dict[str, int], plan: Optional[Dict[str, Any]] = None) -> Dict:
    """A course space's state: its course plan (``{}`` for a space without
    one) and its power levels."""
    state = {
        ("m.room.create", ""): _event(
            "m.room.create", {"type": "m.space"}, state_key="", event_id="$create"
        ),
        ("m.room.power_levels", ""): _event(
            "m.room.power_levels", _power(users), state_key="", event_id="$pl"
        ),
    }
    plan = {"uuid": "plan", "l2": "es"} if plan is None else plan
    if plan:
        state[("pangea.course_plan", "")] = _event(
            "pangea.course_plan", plan, state_key="", event_id="$plan"
        )
    return state


def _module(history: Optional[Dict[str, Any]] = None) -> Any:
    api = Mock()
    api.is_mine = lambda user_id: user_id.endswith(":test")
    store = Mock()
    events = dict(history or {})
    store.get_event = AsyncMock(side_effect=lambda event_id, **_: events.get(event_id))
    api._hs.get_datastores.return_value.main = store
    api.create_and_send_event_into_room = AsyncMock()
    module = RejoinAsMember(api)
    return module, api, store


class TestTheHookDoesAlmostNothingForAnOrdinaryJoin(unittest.IsolatedAsyncioTestCase):
    """A class joining fires the hook once per student: everything that is
    not a returning member with a raised entry is decided from the event and
    the state Synapse passes, with no read and no background work."""

    async def _hook(self, event: Any, state: Dict):
        module, api, store = _module()
        await module.on_new_event(event, state)
        clock = api._hs.get_clock.return_value
        return clock.call_later.call_count, store, api

    async def test_a_plain_first_join_reads_no_history_and_writes_nothing(self):
        scheduled, store, api = await self._hook(
            _member("join", "$join"), _state({OWNER: 150})
        )
        self.assertEqual(scheduled, 0)
        store.get_event.assert_not_called()
        api.create_and_send_event_into_room.assert_not_called()

    async def test_a_member_at_the_default_is_not_looked_at(self):
        scheduled, store, _ = await self._hook(
            _member("join", "$join", replaces="$leave"), _state({USER: 0})
        )
        self.assertEqual(scheduled, 0)
        store.get_event.assert_not_called()

    async def test_a_room_that_is_not_a_course_is_not_looked_at(self):
        # A space without a course plan, as the only-teacher rule reads one.
        scheduled, store, _ = await self._hook(
            _member("join", "$join", replaces="$leave"), _state({USER: 100}, plan={})
        )
        self.assertEqual(scheduled, 0)
        store.get_event.assert_not_called()

    async def test_a_bot_or_a_remote_user_is_not_looked_at(self):
        for user_id in ("@bot:test", "@someone:elsewhere"):
            with self.subTest(user_id=user_id):
                join = _event(
                    "m.room.member", {"membership": "join"}, state_key=user_id
                )
                scheduled, store, _ = await self._hook(join, _state({user_id: 100}))
                self.assertEqual(scheduled, 0)
                store.get_event.assert_not_called()

    async def test_events_other_than_a_join_are_not_looked_at(self):
        for event in (
            _member("leave", "$leave"),
            _member("invite", "$invite"),
            _event("m.room.power_levels", _power({USER: 100}), state_key=""),
        ):
            with self.subTest(event=event.content):
                scheduled, store, _ = await self._hook(event, _state({USER: 100}))
                self.assertEqual(scheduled, 0)

    async def test_a_joiner_holding_a_raised_entry_is_handed_to_the_background(self):
        join = _member("join", "$join", replaces="$leave")
        module, api, store = _module()
        await module.on_new_event(join, _state({USER: 100}))
        clock = api._hs.get_clock.return_value
        self.assertEqual(clock.call_later.call_count, 1)
        args = clock.call_later.call_args.args
        self.assertIs(args[1], api.run_as_background_process)
        self.assertEqual(args[3], module.lower_returning_member)
        self.assertIs(args[4], join)
        # Her entry as the join found it, so a later change is told apart.
        self.assertEqual(args[5], 100)
        # Still nothing read inline: the walk back is the background's.
        store.get_event.assert_not_called()


class TestWhichJoinsAreReturns(unittest.IsolatedAsyncioTestCase):
    async def _via(self, join: Any, history: Dict[str, Any]):
        _, _, store = _module(history)
        return await rejoin_via(store, join)

    async def test_a_first_join_is_not_a_return(self):
        self.assertEqual(await self._via(_member("join", "$join"), {}), (False, False))

    async def test_an_accepted_first_invitation_is_not_a_return(self):
        history = {"$invite": _member("invite", "$invite", **{JOINED_VIA: VIA_CODE})}
        self.assertEqual(
            (await self._via(_member("join", "$join", replaces="$invite"), history))[0],
            False,
        )

    async def test_a_join_straight_after_a_leave_or_ban_is_a_return(self):
        for membership in ("leave", "ban"):
            with self.subTest(membership=membership):
                history = {"$prior": _member(membership, "$prior")}
                self.assertEqual(
                    await self._via(
                        _member("join", "$join", replaces="$prior"), history
                    ),
                    (True, False),
                )

    async def test_the_way_back_through_an_invitation_and_a_request(self):
        history = {
            "$invite": _member(
                "invite", "$invite", replaces="$knock", **{JOINED_VIA: VIA_CODE}
            ),
            "$knock": _member("knock", "$knock", replaces="$leave"),
            "$leave": _member("leave", "$leave", replaces="$first"),
        }
        self.assertEqual(
            await self._via(_member("join", "$join", replaces="$invite"), history),
            (True, False),
        )

    async def test_the_path_is_the_joins_own_or_the_accepted_invitations(self):
        own = _member(
            "join", "$join", replaces="$leave", **{JOINED_VIA: VIA_INSTRUCTOR}
        )
        self.assertEqual(
            await self._via(own, {"$leave": _member("leave", "$leave")}),
            (True, True),
        )
        history = {
            "$invite": _member(
                "invite", "$invite", replaces="$leave", **{JOINED_VIA: VIA_INSTRUCTOR}
            ),
            "$leave": _member("leave", "$leave"),
        }
        self.assertEqual(
            await self._via(_member("join", "$join", replaces="$invite"), history),
            (True, True),
        )

    async def test_either_the_join_or_its_invitation_names_the_instructor_path(
        self,
    ):
        history = {
            "$invite": _member(
                "invite", "$invite", replaces="$leave", **{JOINED_VIA: VIA_INSTRUCTOR}
            ),
            "$leave": _member("leave", "$leave"),
        }
        join = _member("join", "$join", replaces="$invite", **{JOINED_VIA: VIA_CODE})
        self.assertEqual(await self._via(join, history), (True, True))
        # A teacher invitation: a plain invitation, then a join that names it.
        history["$invite"] = _member("invite", "$invite", replaces="$leave")
        join = _member(
            "join", "$join", replaces="$invite", **{JOINED_VIA: VIA_INSTRUCTOR}
        )
        self.assertEqual(await self._via(join, history), (True, True))

    async def test_a_profile_change_is_not_a_return(self):
        history = {"$join0": _member("join", "$join0", replaces="$leave")}
        self.assertEqual(
            (await self._via(_member("join", "$join", replaces="$join0"), history))[0],
            False,
        )

    async def test_a_long_run_of_requests_is_read_to_its_end(self):
        # However many times she knocked, the answer is what came before.
        for first, returning in ((None, False), ("leave", True)):
            with self.subTest(before=first):
                history = {
                    f"$knock{n}": _member(
                        "knock", f"$knock{n}", replaces=f"$knock{n + 1}"
                    )
                    for n in range(50)
                }
                history["$knock49"] = _member(
                    "knock", "$knock49", replaces="$first" if first else None
                )
                if first:
                    history["$first"] = _member(first, "$first")
                history["$invite"] = _member("invite", "$invite", replaces="$knock0")
                self.assertEqual(
                    await self._via(
                        _member("join", "$join", replaces="$invite"), history
                    ),
                    (returning, False),
                )

    async def test_history_that_cannot_be_read_is_reported_not_guessed(self):
        with self.assertRaises(RuntimeError):
            await self._via(_member("join", "$join", replaces="$gone"), {})


class TestWhatAReturnGrants(unittest.TestCase):
    def test_lowered_to_what_the_join_grants_and_never_raised(self):
        cases = [
            # (entry, the instructor path, the entry after; None: no write)
            (100, False, "removed"),
            (150, False, "removed"),
            (50, False, "removed"),
            (150, True, 100),
            (100, True, None),
            (50, True, None),
        ]
        for entry, instructor, after in cases:
            with self.subTest(entry=entry, instructor=instructor):
                content = lowered_power_levels(
                    _power({USER: entry, OWNER: 150}), USER, instructor
                )
                if after is None:
                    self.assertIsNone(content)
                    continue
                assert content is not None
                if after == "removed":
                    self.assertNotIn(USER, content["users"])
                else:
                    self.assertEqual(content["users"][USER], after)
                # Nobody and nothing else is touched.
                self.assertEqual(content["users"][OWNER], 150)
                self.assertEqual(content["events"], {"m.room.power_levels": 100})
                self.assertEqual(content["kick"], 50)

    def test_no_entry_means_no_write(self):
        self.assertIsNone(lowered_power_levels(_power({OWNER: 150}), USER, False))


class TestTheReturningMemberIsLowered(unittest.IsolatedAsyncioTestCase):
    def _history(self, invite_via: str = VIA_CODE) -> Dict[str, Any]:
        return {
            "$invite": _member(
                "invite", "$invite", replaces="$leave", **{JOINED_VIA: invite_via}
            ),
            "$leave": _member("leave", "$leave"),
        }

    def _room(
        self,
        api: Any,
        users: Dict[str, int],
        member: str = "join",
        member_id: str = "$join",
    ) -> None:
        """The room as the background finds it; by default her membership is
        still the join that asked."""
        state = {
            ("m.room.power_levels", ""): _event(
                "m.room.power_levels", _power(users), state_key="", event_id="$pl"
            ),
            ("m.room.member", USER): _member(member, member_id),
        }
        api.get_room_state = AsyncMock(return_value=state)

    async def _back(self, module: Any, seen: int) -> None:
        """She comes back through the invitation in ``_history``, holding
        ``seen`` as the join found it."""
        await module.lower_returning_member(
            _member("join", "$join", replaces="$invite"), seen
        )

    def _sent(self, api: Any) -> Dict[str, Any]:
        api.create_and_send_event_into_room.assert_awaited_once()
        return api.create_and_send_event_into_room.await_args.args[0]

    async def test_an_admin_back_by_class_code_lowers_her_own_entry(self):
        module, api, _ = _module(self._history())
        self._room(api, {USER: 100, OWNER: 150})
        await self._back(module, 100)
        sent = self._sent(api)
        self.assertEqual(sent["sender"], USER)
        self.assertEqual(sent["type"], "m.room.power_levels")
        self.assertEqual(sent["state_key"], "")
        self.assertEqual(sent["content"]["users"], {OWNER: 150})

    async def test_an_owner_back_by_class_code_is_a_member(self):
        module, api, _ = _module(self._history())
        self._room(api, {USER: 150, OWNER: 150})
        await self._back(module, 150)
        sent = self._sent(api)
        self.assertEqual(sent["sender"], USER)
        self.assertEqual(sent["content"]["users"], {OWNER: 150})

    async def test_an_owner_back_by_teacher_invitation_is_an_admin(self):
        module, api, _ = _module(self._history(VIA_INSTRUCTOR))
        self._room(api, {USER: 150, OWNER: 150})
        await self._back(module, 150)
        self.assertEqual(self._sent(api)["content"]["users"], {USER: 100, OWNER: 150})

    async def test_an_admin_code_grant_is_left_as_it_is(self):
        module, api, _ = _module(self._history(VIA_INSTRUCTOR))
        self._room(api, {USER: 100, OWNER: 150})
        await self._back(module, 100)
        api.create_and_send_event_into_room.assert_not_called()

    async def test_a_first_join_is_left_as_it_is(self):
        module, api, _ = _module()
        self._room(api, {USER: 150})
        await module.lower_returning_member(_member("join", "$join"), 150)
        api.create_and_send_event_into_room.assert_not_called()
        api.get_room_state.assert_not_called()

    async def test_below_the_level_to_change_power_the_strongest_admin_sends(self):
        module, api, _ = _module(self._history())
        self._room(api, {USER: 50, OWNER: 150})
        with patch.object(
            rejoin_as_member, "select_state_sender", AsyncMock(return_value=OWNER)
        ) as select:
            await self._back(module, 50)
        select.assert_awaited_once_with(api, ROOM, "m.room.power_levels")
        sent = self._sent(api)
        self.assertEqual(sent["sender"], OWNER)
        self.assertEqual(sent["content"]["users"], {OWNER: 150})

    async def test_a_teacher_is_lowered_only_by_herself(self):
        # Where changing power levels takes more than she holds, no one else
        # lowers her: the only-teacher rule judges only a sender's own
        # step-down. Reported instead.
        module, api, _ = _module(self._history())
        state_power = _power({USER: 100, OWNER: 150})
        state_power["events"] = {"m.room.power_levels": 150}
        api.get_room_state = AsyncMock(
            return_value={
                ("m.room.power_levels", ""): _event(
                    "m.room.power_levels", state_power, state_key="", event_id="$pl"
                ),
                ("m.room.member", USER): _member("join", "$join"),
            }
        )
        with (
            patch.object(
                rejoin_as_member, "select_state_sender", AsyncMock(return_value=OWNER)
            ) as select,
            patch.object(rejoin_as_member, "capture_exception") as exception,
            self.assertLogs(rejoin_as_member.logger, "WARNING"),
        ):
            await self._back(module, 100)
        select.assert_not_called()
        api.create_and_send_event_into_room.assert_not_called()
        exception.assert_called_once()

    async def test_a_newer_membership_of_hers_stands(self):
        # She left again, or left and came back another way: that membership
        # has its own say, and this older join changes nothing.
        for membership, event_id in (("leave", "$left"), ("join", "$again")):
            with self.subTest(membership=membership):
                module, api, _ = _module(self._history())
                self._room(api, {USER: 100, OWNER: 150}, membership, event_id)
                await self._back(module, 100)
                api.create_and_send_event_into_room.assert_not_called()

    async def test_a_level_set_since_the_join_stands(self):
        # An owner who came back at 150 was made an admin (100) before this
        # ran: that is a newer decision.
        module, api, _ = _module(self._history())
        self._room(api, {USER: 100, OWNER: 150})
        await self._back(module, 150)
        api.create_and_send_event_into_room.assert_not_called()

    async def test_the_only_teacher_keeps_the_role_and_it_is_reported(self):
        module, api, _ = _module(self._history())
        self._room(api, {USER: 100})
        api.create_and_send_event_into_room.side_effect = SynapseError(
            409, ONLY_TEACHER_REASON, errcode=ONLY_TEACHER_ERRCODE
        )
        with (
            patch.object(rejoin_as_member, "capture_message") as message,
            patch.object(rejoin_as_member, "capture_exception") as exception,
            self.assertLogs(rejoin_as_member.logger, "WARNING"),
        ):
            await self._back(module, 100)
        api.create_and_send_event_into_room.assert_awaited_once()
        message.assert_called_once()
        self.assertEqual(message.call_args.kwargs["tags"], {"room_id": ROOM})
        exception.assert_not_called()

    async def test_any_other_failure_is_reported(self):
        module, api, _ = _module(self._history())
        self._room(api, {USER: 100, OWNER: 150})
        failure = RuntimeError("persist failed")
        api.create_and_send_event_into_room.side_effect = failure
        with (
            patch.object(rejoin_as_member, "capture_exception") as exception,
            self.assertLogs(rejoin_as_member.logger, "WARNING"),
        ):
            await self._back(module, 100)
        exception.assert_called_once_with(failure)


if __name__ == "__main__":
    unittest.main()
