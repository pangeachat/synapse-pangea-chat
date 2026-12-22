from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from synapse_pangea_chat.unread_counts.unread_counts import (
    MAX_ROOMS,
    UnreadCounts,
    parse_room_ids,
)


class TestParseRoomIds(unittest.TestCase):
    def test_distinct_ids_in_the_order_asked(self) -> None:
        body = json.dumps({"rooms": ["!b:home", "!a:home", "!b:home"]}).encode()
        self.assertEqual(parse_room_ids(body), ["!b:home", "!a:home"])

    def test_the_cap_is_inclusive(self) -> None:
        ids = [f"!r{n}:home" for n in range(MAX_ROOMS + 1)]
        self.assertEqual(
            parse_room_ids(json.dumps({"rooms": ids[:-1]}).encode()), ids[:-1]
        )
        self.assertIsNone(parse_room_ids(json.dumps({"rooms": ids}).encode()))

    def test_anything_else_is_refused(self) -> None:
        for raw in (
            b"",
            b"not json",
            b"\xff",
            b"[]",
            b"{}",
            b'{"rooms": "!a:home"}',
            b'{"rooms": {"!a:home": 1}}',
            b'{"rooms": [1]}',
            b'{"rooms": ["#alias:home"]}',
            b'{"rooms": ["!a:home", ""]}',
            b'{"rooms": ["!a:"]}',
            b'{"rooms": ["!a:not a server"]}',
        ):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_room_ids(raw))


class TestCounts(unittest.IsolatedAsyncioTestCase):
    async def _counts(self, enable_push: bool) -> Any:
        store = MagicMock()
        store.get_rooms_for_user = AsyncMock(return_value=frozenset({"!a:home"}))
        store.get_unread_event_push_actions_by_room_for_user = AsyncMock(
            return_value=SimpleNamespace(
                main_timeline=SimpleNamespace(notify_count=2),
                threads={"$root": SimpleNamespace(notify_count=3)},
            )
        )
        api = MagicMock()
        api._hs.config.push.enable_push = enable_push
        api._hs.get_datastores.return_value.main = store
        return await UnreadCounts(api)._counts("@me:home", ["!a:home", "!b:home"])

    async def test_a_server_with_push_off_counts_nothing_as_plain_sync_does(self):
        self.assertEqual(await self._counts(True), {"!a:home": 5})
        self.assertEqual(await self._counts(False), {"!a:home": 0})
