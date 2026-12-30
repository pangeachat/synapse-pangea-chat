"""The code preview lists a course's joined admins, owners included."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from synapse_pangea_chat.preview_with_code.get_preview import (
    get_room_preview_for_code,
)


def _event(content):
    return SimpleNamespace(content=content)


class TestPreviewAdmins(unittest.IsolatedAsyncioTestCase):
    async def test_owner_and_admin_are_listed_and_a_member_is_not(self) -> None:
        api = MagicMock()
        api.get_room_state = AsyncMock(
            return_value={
                ("m.room.power_levels", ""): _event(
                    {"users": {"@owner:x": 150, "@admin:x": 100, "@mod:x": 50}}
                ),
                ("m.room.member", "@owner:x"): _event({"membership": "join"}),
                ("m.room.member", "@admin:x"): _event({"membership": "join"}),
                ("m.room.member", "@mod:x"): _event({"membership": "join"}),
            }
        )

        preview = await get_room_preview_for_code("!c:x", api, [])

        assert preview is not None
        self.assertEqual(
            [admin["user_id"] for admin in preview["admins"]],
            ["@admin:x", "@owner:x"],
        )
