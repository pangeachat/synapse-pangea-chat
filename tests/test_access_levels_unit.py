"""Unit tests for access levels: the config check and who holds a level."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any

from synapse_pangea_chat.access_levels import CONTENT, holds_level, parse_access_levels


class TestParseAccessLevels(unittest.TestCase):
    def test_absent_means_no_account_holds_any_level(self) -> None:
        self.assertEqual(parse_access_levels(None), {})

    def test_a_level_maps_to_its_user_ids(self) -> None:
        self.assertEqual(
            parse_access_levels({"content": ["@cms:x.org", "@b:x.org"]}),
            {"content": ("@cms:x.org", "@b:x.org")},
        )

    def test_an_unknown_level_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown level 'contnet'"):
            parse_access_levels({"contnet": ["@cms:x.org"]})

    def test_anything_but_full_user_ids_is_refused(self) -> None:
        bad: Any
        for bad in ("@cms:x.org", ["cms"], ["@cms"], [1], {"@cms:x.org": True}):
            with self.assertRaisesRegex(ValueError, "full Matrix user IDs"):
                parse_access_levels({"content": bad})

    def test_a_value_that_is_no_mapping_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "must map a level"):
            parse_access_levels(["@cms:x.org"])


class TestHoldsLevel(unittest.IsolatedAsyncioTestCase):
    def _api(self, admins: set) -> Any:
        async def is_user_admin(user_id: str) -> bool:
            return user_id in admins

        return SimpleNamespace(is_user_admin=is_user_admin)

    async def test_listed_account_holds_the_level_without_being_admin(self) -> None:
        config: Any = SimpleNamespace(access_levels={CONTENT: ("@cms:x.org",)})
        self.assertTrue(
            await holds_level(self._api(set()), config, "@cms:x.org", CONTENT)
        )

    async def test_server_admin_holds_every_level(self) -> None:
        config: Any = SimpleNamespace(access_levels={})
        self.assertTrue(
            await holds_level(self._api({"@op:x.org"}), config, "@op:x.org", CONTENT)
        )

    async def test_anyone_else_does_not(self) -> None:
        config: Any = SimpleNamespace(access_levels={CONTENT: ("@cms:x.org",)})
        self.assertFalse(
            await holds_level(self._api(set()), config, "@user:x.org", CONTENT)
        )
