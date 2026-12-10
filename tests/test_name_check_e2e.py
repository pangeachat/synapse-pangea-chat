"""E2E: a real homeserver refuses a display name at the standard endpoint.

Proves the wrapper is on the path Synapse's own client API takes, which the
unit tests (a faked ProfileHandler) cannot. The mock moderation server flags
any text containing FLAGME and sends no scores, so a flagged name is refused
on the service's own verdict.
"""

from __future__ import annotations

from urllib.parse import quote

import requests

from synapse_pangea_chat.moderation.refusal import AUTOMATED_FIELD, REASON_FIELD
from synapse_pangea_chat.name_checks.hook import NAME_REFUSED_RULE

from .base_e2e import BaseSynapseE2ETest
from .mock_moderation_server import FLAG_MARKER, MockModerationServer


class TestNameCheckE2E(BaseSynapseE2ETest):
    mock_moderation: MockModerationServer

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.mock_moderation = MockModerationServer().start()
        cls.addClassCleanup(cls.mock_moderation.stop)

    def setUp(self) -> None:
        super().setUp()
        self.mock_moderation.reset()

    async def _checked_homeserver(self) -> None:
        await self.homeserver(
            module_config={
                "moderation": {
                    "choreo_base_url": self.mock_moderation.base_url,
                    "choreo_access_token": "syt_mock_service_token",
                },
                "name_checks": {"enabled": True},
            },
            # As production: the module refuses to start without it.
            synapse_config_overrides={"allow_per_room_profiles": False},
        )

    def _url(self, user_id: str) -> str:
        return (
            f"{self.server_url}/_matrix/client/v3/profile/"
            f"{quote(user_id)}/displayname"
        )

    def _set_name(self, user_id: str, token: str, name: str) -> requests.Response:
        return requests.put(
            self._url(user_id),
            json={"displayname": name},
            headers={"Authorization": f"Bearer {token}"},
        )

    def _name(self, user_id: str) -> object:
        return requests.get(self._url(user_id)).json().get("displayname")

    async def test_refused_name_is_not_saved(self) -> None:
        await self._checked_homeserver()
        user_id, token = await self.new_user("refused")
        self.assertEqual(self._set_name(user_id, token, "Ana").status_code, 200)

        response = self._set_name(user_id, token, f"{FLAG_MARKER} Bob")

        self.assertEqual(response.status_code, 403, response.text)
        body = response.json()
        self.assertEqual(body["errcode"], "M_FORBIDDEN")
        self.assertEqual(body[REASON_FIELD], NAME_REFUSED_RULE)
        self.assertIs(body[AUTOMATED_FIELD], True)
        self.assertEqual(self._name(user_id), "Ana")

    async def test_clean_name_is_checked_and_saved(self) -> None:
        await self._checked_homeserver()
        user_id, token = await self.new_user("clean")

        response = self._set_name(user_id, token, "Ana Lucía")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._name(user_id), "Ana Lucía")
        self.assertIn("Ana Lucía", self.mock_moderation.seen_texts)

    async def test_name_saves_on_word_lists_during_an_outage(self) -> None:
        await self._checked_homeserver()
        user_id, token = await self.new_user("outage")
        self.mock_moderation.fail_with(503)

        response = self._set_name(user_id, token, "Bob")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._name(user_id), "Bob")

    async def test_per_room_name_becomes_the_profile_name(self) -> None:
        await self._checked_homeserver()
        user_id, token = await self.new_user("perroom")
        self.assertEqual(self._set_name(user_id, token, "Ana").status_code, 200)
        room_id = await self.create_private_room(token)
        member_url = (
            f"{self.server_url}/_matrix/client/v3/rooms/{quote(room_id)}"
            f"/state/m.room.member/{quote(user_id)}"
        )
        headers = {"Authorization": f"Bearer {token}"}

        response = requests.put(
            member_url,
            json={"membership": "join", "displayname": f"{FLAG_MARKER} Bob"},
            headers=headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        stored = requests.get(member_url, headers=headers).json()
        self.assertEqual(stored.get("displayname"), "Ana")
