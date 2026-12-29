"""Unit tests for the email pusher removal and its config."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from synapse_pangea_chat import PangeaChat
from synapse_pangea_chat.email_pushers import remove_email_pushers

USER = "@alice:my.domain.name"
ADDRESS = "alice@example.test"


def _api_with_pushers(*pushers: tuple[str, str]) -> tuple[MagicMock, AsyncMock]:
    api = MagicMock()
    api._hs.get_datastores.return_value.main.get_pushers_by_user_id = AsyncMock(
        return_value=[
            SimpleNamespace(app_id=app_id, pushkey=pushkey)
            for app_id, pushkey in pushers
        ]
    )
    remove_pusher = AsyncMock()
    api._hs.get_pusherpool.return_value.remove_pusher = remove_pusher
    return api, remove_pusher


class TestRemoveEmailPushers(unittest.IsolatedAsyncioTestCase):
    async def test_an_address_removes_only_its_own_email_pusher(self):
        api, remove_pusher = _api_with_pushers(
            ("m.email", ADDRESS),
            ("m.email", "other@example.test"),
            # A push device is never matched, even if its key reads as the address.
            ("com.app", ADDRESS),
        )

        self.assertEqual(await remove_email_pushers(api, USER, address=ADDRESS), 1)

        remove_pusher.assert_awaited_once_with("m.email", ADDRESS, USER)
        api._hs.get_notifier.return_value.on_new_replication_data.assert_called_once()

    async def test_the_pusher_is_removed_under_its_stored_casing(self):
        api, remove_pusher = _api_with_pushers(("m.email", "Alice@Example.test"))

        self.assertEqual(await remove_email_pushers(api, USER, address=ADDRESS), 1)

        remove_pusher.assert_awaited_once_with("m.email", "Alice@Example.test", USER)

    async def test_without_an_address_every_email_pusher_goes(self):
        api, remove_pusher = _api_with_pushers(
            ("m.email", ADDRESS), ("m.email", "other@example.test"), ("com.app", "key")
        )

        self.assertEqual(await remove_email_pushers(api, USER), 2)
        self.assertEqual(remove_pusher.await_count, 2)


class TestConfig(unittest.TestCase):
    BASE = {
        "cms_base_url": "http://cms.example.test",
        "cms_service_api_key": "test-api-key",
    }

    def test_the_limits_must_be_positive_integers(self):
        for key in (
            "remove_email_pusher_requests_per_burst",
            "remove_email_pusher_burst_duration_seconds",
        ):
            parsed = PangeaChat.parse_config({**self.BASE, key: 7})
            self.assertEqual(getattr(parsed, key), 7)
            for bad in (0, -1, "10"):
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    PangeaChat.parse_config({**self.BASE, key: bad})


if __name__ == "__main__":
    unittest.main()
