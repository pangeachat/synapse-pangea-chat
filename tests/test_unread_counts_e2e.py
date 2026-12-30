"""Integration tests for the unread_counts endpoint, against plain ``/sync``."""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests

from .base_e2e import BaseSynapseE2ETest

_SYNAPSE_CONFIG = {
    "rc_joins": {"local": {"per_second": 9999, "burst_count": 9999}},
    "rc_message": {"per_second": 9999, "burst_count": 9999},
}


class TestUnreadCountsEndpoint(BaseSynapseE2ETest):
    """Tests for ``POST /_synapse/client/pangea/v1/unread_counts``."""

    async def _server(self) -> None:
        await self.homeserver(synapse_config_overrides=_SYNAPSE_CONFIG)

    def _request(self, method: str, path: str, token: str, body: Any = None) -> Any:
        resp = requests.request(
            method,
            f"{self.server_url}{path}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def _ask(self, body: Any, token: Optional[str]) -> requests.Response:
        return requests.post(
            f"{self.server_url}/_synapse/client/pangea/v1/unread_counts",
            json=body,
            headers={"Authorization": f"Bearer {token}"} if token else {},
        )

    def _counts(self, rooms: List[str], token: str) -> Dict[str, int]:
        resp = self._ask({"rooms": rooms}, token)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(set(resp.json()), {"counts"})
        return resp.json()["counts"]

    def _sync_counts(self, token: str) -> Dict[str, int]:
        """What the student app is given: plain /sync with its own filter."""
        filt = '{"room":{"state":{"lazy_load_members":true}}}'
        joined = self._request(
            "GET", f"/_matrix/client/v3/sync?timeout=0&filter={quote(filt)}", token
        )["rooms"]["join"]
        return {
            room_id: room["unread_notifications"]["notification_count"]
            for room_id, room in joined.items()
        }

    def _room(self, owner: str, *joiners: str) -> str:
        room_id = self._request(
            "POST", "/_matrix/client/v3/createRoom", owner, {"preset": "public_chat"}
        )["room_id"]
        for token in joiners:
            self._request("POST", f"/_matrix/client/v3/join/{quote(room_id)}", token)
        return room_id

    def _say(self, room_id: str, token: str, text: str, **extra: Any) -> str:
        self._txn = getattr(self, "_txn", 0) + 1
        return self._request(
            "PUT",
            f"/_matrix/client/v3/rooms/{quote(room_id)}/send/m.room.message/{self._txn}",
            token,
            {"msgtype": "m.text", "body": text, **extra},
        )["event_id"]

    def _read(self, room_id: str, token: str, event_id: str) -> None:
        self._request(
            "POST",
            f"/_matrix/client/v3/rooms/{quote(room_id)}/receipt/m.read/{quote(event_id)}",
            token,
            {},
        )

    async def test_counts_equal_plain_sync(self) -> None:
        await self._server()
        _, teacher = await self.new_user("teacher")
        _, student = await self.new_user("student")

        never_read, read, threaded, quiet = (
            self._room(student, teacher) for _ in range(4)
        )
        for n in range(3):
            self._say(never_read, student, f"never read {n}")
        first = self._say(read, student, "read")
        self._read(read, teacher, first)
        self._say(read, student, "after the receipt")
        root = self._say(threaded, student, "root")
        for n in range(2):
            self._say(
                threaded,
                student,
                f"reply {n}",
                **{"m.relates_to": {"rel_type": "m.thread", "event_id": root}},
            )

        rooms = [never_read, read, threaded, quiet]
        expected = {never_read: 3, read: 1, threaded: 3, quiet: 0}
        self.assertEqual(self._counts(rooms, teacher), expected)
        self.assertEqual(self._sync_counts(teacher), expected)

        # Each caller gets their own: the sender has nothing unread.
        self.assertEqual(self._counts(rooms, student), dict.fromkeys(rooms, 0))

        # A new message and a receipt both drop the cached count.
        last = self._say(never_read, student, "one more")
        self.assertEqual(self._counts([never_read], teacher), {never_read: 4})
        self._read(never_read, teacher, last)
        self.assertEqual(self._counts([never_read], teacher), {never_read: 0})

    async def test_a_muted_chat_counts_what_plain_sync_counts(self) -> None:
        await self._server()
        teacher_id, teacher = await self.new_user("teacher")
        _, student = await self.new_user("student")
        mentions_only = self._room(student, teacher)
        silenced = self._room(student, teacher)
        # The two rules the student app writes: "mute", and its harder mute.
        self._request(
            "PUT",
            f"/_matrix/client/v3/pushrules/global/room/{quote(mentions_only)}",
            teacher,
            {"actions": []},
        )
        self._request(
            "PUT",
            f"/_matrix/client/v3/pushrules/global/override/{quote(silenced)}",
            teacher,
            {
                "actions": [],
                "conditions": [
                    {"kind": "event_match", "key": "room_id", "pattern": silenced}
                ],
            },
        )
        for room_id in (mentions_only, silenced):
            self._say(room_id, student, "hello")
            self._say(
                room_id,
                student,
                "hello teacher",
                **{"m.mentions": {"user_ids": [teacher_id]}},
            )

        expected = {mentions_only: 1, silenced: 0}
        self.assertEqual(self._counts([mentions_only, silenced], teacher), expected)
        self.assertEqual(self._sync_counts(teacher), expected)

    async def test_only_the_callers_joined_rooms_are_answered(self) -> None:
        await self._server()
        _, teacher = await self.new_user("teacher")
        invited_id, invited = await self.new_user("invited")
        _, outsider = await self.new_user("outsider")
        room = self._room(teacher)
        left = self._room(teacher, outsider)
        self._request(
            "POST", f"/_matrix/client/v3/rooms/{quote(left)}/leave", outsider, {}
        )
        self._request(
            "POST",
            f"/_matrix/client/v3/rooms/{quote(room)}/invite",
            teacher,
            {"user_id": invited_id},
        )
        self._say(room, teacher, "hello")
        self._say(left, teacher, "hello")

        asked = [room, left, "!doesnotexist:my.domain.name"]
        self.assertEqual(self._counts(asked, outsider), {})
        self.assertEqual(self._counts(asked, invited), {})
        self.assertEqual(self._counts(asked, teacher), {room: 0, left: 0})

        self.assertEqual(self._ask({"rooms": [room]}, None).status_code, 401)
        self.assertEqual(self._ask({"rooms": [room]}, "wrong").status_code, 401)
        self.assertEqual(self._ask({"rooms": ["nope"]}, teacher).status_code, 400)
