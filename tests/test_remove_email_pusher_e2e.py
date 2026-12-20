"""Integration tests for the remove_email_pusher endpoint, on a real homeserver."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote

import requests

from .base_e2e import BaseSynapseE2ETest


class RemoveEmailPusherHelpers:
    """Helpers shared by the test classes, one class per module config."""

    def _call(self, body: Any, access_token: Optional[str]) -> requests.Response:
        headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}
        return requests.post(
            f"{self.server_url}/_synapse/client/pangea/v1/remove_email_pusher",
            json=body,
            headers=headers,
        )

    def _bind_emails(self, admin_token: str, user_id: str, *addresses: str) -> None:
        resp = requests.put(
            f"{self.server_url}/_synapse/admin/v2/users/{quote(user_id, safe='')}",
            json={"threepids": [{"medium": "email", "address": a} for a in addresses]},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def _set_pusher(self, token: str, kind: str, app_id: str, pushkey: str) -> None:
        resp = requests.post(
            f"{self.server_url}/_matrix/client/v3/pushers/set",
            json={
                "kind": kind,
                "app_id": app_id,
                "app_display_name": "Test",
                "device_display_name": pushkey,
                "pushkey": pushkey,
                "lang": "en",
                "data": (
                    {"url": "http://127.0.0.1:1/_matrix/push/v1/notify"}
                    if kind == "http"
                    else {}
                ),
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def _pushers(self, token: str) -> Set[Tuple[str, str]]:
        resp = requests.get(
            f"{self.server_url}/_matrix/client/v3/pushers",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return {(p["app_id"], p["pushkey"]) for p in resp.json()["pushers"]}

    def _emails(self, token: str) -> List[str]:
        resp = requests.get(
            f"{self.server_url}/_matrix/client/v3/account/3pid",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return sorted(t["address"] for t in resp.json()["threepids"])


class TestRemoveEmailPusherEndpoint(RemoveEmailPusherHelpers, BaseSynapseE2ETest):
    """Tests for ``POST /_synapse/client/pangea/v1/remove_email_pusher``."""

    CONFIG: Dict[str, Any] = {"remove_email_pusher_requests_per_burst": 100}

    async def test_removes_one_address_and_keeps_everything_else(self) -> None:
        await self.homeserver(module_config=self.CONFIG)
        (_, admin_token) = await self.new_user("rootadmin", admin=True)
        (alice_id, alice_token) = await self.new_user("alice")
        (bob_id, bob_token) = await self.new_user("bob")
        dead = f"dead.{self.tag}@school.edu"
        live = f"live.{self.tag}@school.edu"
        bobs = f"bob.{self.tag}@school.edu"
        self._bind_emails(admin_token, alice_id, dead, live)
        self._bind_emails(admin_token, bob_id, bobs)
        for address in (dead, live):
            self._set_pusher(alice_token, "email", "m.email", address)
        self._set_pusher(alice_token, "http", "com.talktolearn.chat", "device-key")
        self._set_pusher(bob_token, "email", "m.email", bobs)

        resp = self._call({"user_id": alice_id, "address": dead.upper()}, admin_token)

        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json(), {"user_id": alice_id, "removed": 1})
        self.assertEqual(
            self._pushers(alice_token),
            {("m.email", live), ("com.talktolearn.chat", "device-key")},
        )
        self.assertEqual(self._pushers(bob_token), {("m.email", bobs)})
        # Password reset and sign-in use the address, so it stays.
        self.assertEqual(self._emails(alice_token), [dead, live])

        # The module logs the removal without the address. (Synapse's own
        # "Stopping pusher" line names it, as for any removed pusher.)
        logged = [
            line
            for line in self.server_log()
            if "remove_email_pusher" in line and alice_id in line
        ]
        self.assertTrue(logged)
        self.assertFalse([line for line in logged if dead in line.lower()])

        # A repeat, and another account's address, remove nothing.
        for address in (dead, bobs):
            with self.subTest(address=address):
                resp = self._call(
                    {"user_id": alice_id, "address": address}, admin_token
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["removed"], 0)
        self.assertEqual(self._pushers(bob_token), {("m.email", bobs)})

    async def test_only_a_server_admin_may_call_it(self) -> None:
        await self.homeserver(module_config=self.CONFIG)
        (_, admin_token) = await self.new_user("rootadmin", admin=True)
        (alice_id, alice_token) = await self.new_user("alice")
        address = f"alice.{self.tag}@school.edu"
        self._bind_emails(admin_token, alice_id, address)
        self._set_pusher(alice_token, "email", "m.email", address)
        body = {"user_id": alice_id, "address": address}

        # Not even for the caller's own account.
        self.assertEqual(self._call(body, alice_token).status_code, 403)
        self.assertEqual(self._call(body, None).status_code, 401)
        self.assertEqual(self._call(body, "not-a-token").status_code, 401)

        self.assertEqual(self._pushers(alice_token), {("m.email", address)})

    async def test_malformed_requests_are_refused(self) -> None:
        await self.homeserver(module_config=self.CONFIG)
        (admin_id, admin_token) = await self.new_user("rootadmin", admin=True)
        address = "person@school.edu"

        for body in (
            [admin_id, address],
            {},
            {"user_id": admin_id},
            {"address": address},
            {"user_id": "alice", "address": address},
            {"user_id": "@alice:elsewhere.example", "address": address},
            {"user_id": 7, "address": address},
            {"user_id": admin_id, "address": "not-an-address"},
        ):
            with self.subTest(body=body):
                self.assertEqual(self._call(body, admin_token).status_code, 400)


class TestRemoveEmailPusherRateLimit(RemoveEmailPusherHelpers, BaseSynapseE2ETest):
    """The endpoint with a per-caller budget of three calls a minute."""

    async def test_rate_limit_applies_per_caller(self) -> None:
        await self.homeserver(
            module_config={"remove_email_pusher_requests_per_burst": 3}
        )
        (admin_id, admin_token) = await self.new_user("rootadmin", admin=True)
        (_, other_token) = await self.new_user("otheradmin", admin=True)
        body = {"user_id": admin_id, "address": "person@school.edu"}

        for _ in range(3):
            self.assertEqual(self._call(body, admin_token).status_code, 200)
        self.assertEqual(self._call(body, admin_token).status_code, 429)
        self.assertEqual(self._call(body, other_token).status_code, 200)
