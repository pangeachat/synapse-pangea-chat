"""A role does not survive leaving a course: a removed admin or a departed
owner who comes back is a Member, unless the way back itself makes them an
Admin (``rejoin_as_member``)."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

import requests

from synapse_pangea_chat.email_invite.course_space_defaults import (
    DEFAULT_SPACE_POWER_LEVELS,
)

from .base_e2e import BaseSynapseE2ETest


class TestRejoinAsMemberE2E(BaseSynapseE2ETest):
    # -- helpers ---------------------------------------------------------

    def _headers(self, token: str) -> Dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def _room_url(self, room_id: str) -> str:
        return f"{self.server_url}/_matrix/client/v3/rooms/{quote(room_id, safe='')}"

    def _code(self, kind: str) -> str:
        # Seven letters and digits, with a digit (the test tag has one), and
        # unique to this test on the shared homeserver.
        return f"{kind}{self.tag}".ljust(7, "0")

    def _course(self, owner_id: str, owner_token: str, owner_level: int = 150) -> str:
        """A course space as the module provisions one: knock with a class
        code, the course power levels, and a course plan."""
        power = deepcopy(DEFAULT_SPACE_POWER_LEVELS)
        power["users"] = {owner_id: owner_level}
        response = requests.post(
            f"{self.server_url}/_matrix/client/v3/createRoom",
            headers=self._headers(owner_token),
            json={
                "visibility": "private",
                "preset": "private_chat",
                "creation_content": {"type": "m.space"},
                "power_level_content_override": power,
                "initial_state": [
                    {
                        "type": "m.room.join_rules",
                        "state_key": "",
                        "content": {
                            "join_rule": "knock",
                            "access_code": self._code("cl"),
                        },
                    },
                    {
                        "type": "pangea.course_plan",
                        "state_key": "",
                        "content": {"uuid": "plan", "l2": "es"},
                    },
                ],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["room_id"]

    def _post(self, url: str, token: str, body: Optional[Dict] = None) -> None:
        response = requests.post(url, headers=self._headers(token), json=body or {})
        self.assertEqual(response.status_code, 200, response.text)

    def _power(self, room_id: str, token: str) -> Dict[str, Any]:
        response = requests.get(
            f"{self._room_url(room_id)}/state/m.room.power_levels/",
            headers=self._headers(token),
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _set_level(self, room_id: str, user_id: str, level: int, token: str) -> None:
        power = self._power(room_id, token)
        power["users"] = {**power.get("users", {}), user_id: level}
        response = requests.put(
            f"{self._room_url(room_id)}/state/m.room.power_levels/",
            headers=self._headers(token),
            json=power,
        )
        self.assertEqual(response.status_code, 200, response.text)

    async def _member(
        self, room_id: str, owner_token: str, name: str, level: int
    ) -> Tuple[str, str]:
        user_id, token = await self.new_user(name)
        self._post(
            f"{self._room_url(room_id)}/invite", owner_token, {"user_id": user_id}
        )
        self._post(f"{self._room_url(room_id)}/join", token)
        self._set_level(room_id, user_id, level, owner_token)
        return user_id, token

    async def _come_back_with(
        self, code: str, room_id: str, user_id: str, token: str, reader: str
    ) -> None:
        """Knock with a code, wait for the module's invitation, then join, as
        the app does."""
        response = requests.post(
            f"{self.server_url}/_synapse/client/pangea/v1/knock_with_code",
            headers=self._headers(token),
            json={"access_code": code},
        )
        self.assertEqual(response.status_code, 200, response.text)
        url = f"{self._room_url(room_id)}/state/m.room.member/{quote(user_id)}"
        for _ in range(100):
            member = requests.get(url, headers=self._headers(reader))
            if member.status_code == 200 and member.json().get("membership") in (
                "invite",
                "join",
            ):
                break
            await asyncio.sleep(0.1)
        else:
            self.fail(f"{user_id} was never invited back to {room_id}")
        self._post(f"{self.server_url}/_matrix/client/v3/join/{quote(room_id)}", token)

    async def _logged(self, needle: str) -> None:
        """Wait for the module's own line for this return: the decision is
        made in the background, after the join is answered."""
        for _ in range(150):
            if any(needle in line for line in self.server_log()):
                return
            await asyncio.sleep(0.1)
        self.fail(f"never logged: {needle}")

    # -- tests -----------------------------------------------------------

    async def test_a_removed_admin_back_by_class_code_is_a_member(self) -> None:
        await self.homeserver()
        owner_id, owner_token = await self.new_user("owner")
        room_id = self._course(owner_id, owner_token)
        admin_id, admin_token = await self._member(room_id, owner_token, "admin", 100)
        self._post(
            f"{self._room_url(room_id)}/kick", owner_token, {"user_id": admin_id}
        )

        await self._come_back_with(
            self._code("cl"), room_id, admin_id, admin_token, owner_token
        )

        await self._logged(f"rejoin_as_member lowered {admin_id} in {room_id}")
        power = self._power(room_id, owner_token)
        self.assertNotIn(admin_id, power["users"])
        self.assertEqual(power["users"][owner_id], 150)

    async def test_a_second_owner_back_by_class_code_is_a_member(self) -> None:
        await self.homeserver()
        owner_id, owner_token = await self.new_user("owner")
        room_id = self._course(owner_id, owner_token)
        second_id, second_token = await self._member(
            room_id, owner_token, "second", 150
        )
        self._post(f"{self._room_url(room_id)}/leave", second_token)

        await self._come_back_with(
            self._code("cl"), room_id, second_id, second_token, owner_token
        )

        await self._logged(f"rejoin_as_member lowered {second_id} in {room_id}")
        power = self._power(room_id, owner_token)
        self.assertNotIn(second_id, power["users"])
        self.assertEqual(power["users"][owner_id], 150)

    async def test_a_departed_owner_back_by_admin_code_is_an_admin(self) -> None:
        await self.homeserver()
        owner_id, owner_token = await self.new_user("owner")
        room_id = self._course(owner_id, owner_token)
        second_id, second_token = await self._member(
            room_id, owner_token, "second", 150
        )
        self._post(f"{self._room_url(room_id)}/leave", second_token)
        admin_code = self._code("ad")
        response = requests.put(
            f"{self._room_url(room_id)}/state/m.room.join_rules/",
            headers=self._headers(owner_token),
            json={
                "join_rule": "knock",
                "access_code": self._code("cl"),
                "admin_access_code": admin_code,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)

        await self._come_back_with(
            admin_code, room_id, second_id, second_token, owner_token
        )

        # The admin code made her an Admin before she joined; the return
        # leaves that as it is.
        await self._logged(f"rejoin_as_member kept {second_id} at 100 in {room_id}")
        power = self._power(room_id, owner_token)
        self.assertEqual(power["users"][second_id], 100)
        self.assertEqual(power["users"][owner_id], 150)

    async def test_a_courses_only_teacher_back_by_class_code_keeps_the_role(
        self,
    ) -> None:
        await self.homeserver()
        # A course from before owners: its teacher holds 100. The bot, joined
        # at 100 too, is no teacher, but it can still send the class code's
        # invitation once she is gone.
        teacher_id, teacher_token = await self.new_user("teacher")
        room_id = self._course(teacher_id, teacher_token, owner_level=100)
        _, bot_token = await self._member(room_id, teacher_token, "bot-helper", 100)
        await self.leave_as_last_teacher(room_id, teacher_token)

        await self._come_back_with(
            self._code("cl"), room_id, teacher_id, teacher_token, bot_token
        )

        await self._logged(
            f"rejoin_as_member kept {teacher_id}'s role in {room_id}: "
            "the course's only teacher"
        )
        self.assertEqual(self._power(room_id, bot_token)["users"][teacher_id], 100)
