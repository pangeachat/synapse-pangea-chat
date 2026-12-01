"""What the room preview returns of a course's own Can-Do list and its pins
(room_preview/course_list.py, pangeachat/client#9848).

The preview answers anyone signed in, so it returns only what a preview shows.
It must also refuse what the app refuses for the course's members: the app
drops a whole list when one field fails its strict parse
(``CourseMissionsEvent.tryParse``) or its sender is not a course admin now.

The due dates below were read with Dart 3.41, the SDK of the client's pinned
Flutter (3.41.4), run on the VM and compiled to JavaScript.
"""

from __future__ import annotations

import copy
import json
import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock

from synapse.api.room_versions import RoomVersion, RoomVersions

from synapse_pangea_chat.room_preview.course_list import (
    course_missions_preview,
    teacher_mode_preview,
)
from synapse_pangea_chat.room_preview.get_room_preview import (
    _room_cache,
    get_room_preview,
)

#: A list as Content Studio writes it, with every field it can carry.
STORED_LIST: Dict[str, Any] = {
    "version": 1,
    "revision": 3,
    "time_zone": "America/Chicago",
    "start_date": "2026-09-01",
    "holidays": ["2026-11-26"],
    "missions": [
        {
            "lo_id": "lo-a",
            "activity_ids": ["a1", "a2"],
            "removed_activity_ids": ["a3", "a4"],
            "deleted_activity_ids": ["a4"],
            "note": "Bring a photo of your street.",
            "due_at": "2026-12-05T23:00:00.000Z",
            "city": {"name": "Chicago", "lat_e6": 41878100, "lng_e6": -87629800},
            "activity_versions": {"a1": "v-1"},
            "removed_by_pangea_ids": ["a5"],
        },
        {"lo_id": "lo-b", "activity_ids": []},
    ],
    "removed_missions": [
        {
            "lo_id": "lo-c",
            "activity_ids": ["c1", "c2"],
            "shown_count": 1,
            "activity_versions": {"c1": "v-2"},
            "deleted_activity_ids": [],
        }
    ],
}

PREVIEWED_LIST = {
    "version": 1,
    "revision": 3,
    "missions": [
        {
            "lo_id": "lo-a",
            "activity_ids": ["a1", "a2"],
            "note": "Bring a photo of your street.",
        },
        {"lo_id": "lo-b", "activity_ids": []},
    ],
}

#: (due date, whether Dart reads it), checked against Dart on the VM and in
#: JavaScript; the two agree on every one but the last.
DUE_DATES: List[Tuple[str, bool]] = [
    ("2026-12-05T17:00:00.000Z", True),
    ("2026-12-05T17:00Z", True),
    ("2026-12-05T17:00:00+01:00", True),
    ("2026-12-05T17:00:00+0100", True),
    ("2026-12-05T17:00:00 +01:00", True),
    ("2026-12-05T17:00:00.000+05:30", True),
    ("20261205T170000Z", True),
    ("2026-12-05T17:00:00,5Z", True),
    ("2026-12-05T17:00:00.1234567890Z", True),
    ("-2026-12-05T17:00:00Z", True),
    # Dart carries a field past its limit into the next one.
    ("2026-13-45T99:99:99Z", True),
    ("2026-12-05T17:00:00+99:99", True),
    # The ends of Dart's range, 100,000,000 days either side of 1970.
    ("+275760-09-13T00:00:00Z", True),
    ("+275760-09-13T01:00:00+01:00", True),
    ("-271821-04-20T00:00:00Z", True),
    ("+275760-09-13T00:00:00.000001Z", False),
    ("+275760-09-13T00:00:00-00:01", False),
    ("-271821-04-19T23:59:59.999Z", False),
    # The app wants an instant: Z or an offset of hours and minutes.
    ("2026-12-05T17:00:00", False),
    ("2026-12-05", False),
    ("2026-12-05T17:00:00z", False),
    ("2026-12-05T17:00:00-05", False),
    ("2026-12-05 17:00:00Z", False),
    # Dart's grammar.
    ("2026-1-05T17:00:00Z", False),
    ("2026-12-05T17:00:00.Z", False),
    ("2026-12-05t17:00:00Z", False),
    ("2026-12-05T17:00:00+01:00x", False),
    ("2026-12-05T17:00:00Z\n", False),
    ("١٢٣٤-12-05T17:00:00Z", False),
    # Past the range; the app on the web refuses it, while a phone's 64-bit
    # arithmetic wraps and reads it. The preview follows the web.
    ("999999-01-01T00:00:00Z", False),
]


def _with(path: List[Any], value: Any) -> Dict[str, Any]:
    """STORED_LIST with the field at ``path`` set to ``value`` (or removed,
    for ``...``)."""
    content = copy.deepcopy(STORED_LIST)
    target: Any = content
    for step in path[:-1]:
        target = target[step]
    if value is ...:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return content


class TestCourseMissionsPreview(unittest.TestCase):
    def test_keeps_what_a_preview_shows(self) -> None:
        self.assertEqual(course_missions_preview(STORED_LIST), PREVIEWED_LIST)

    def test_a_list_the_app_refuses_is_no_list(self) -> None:
        refused: List[Tuple[List[Any], Any]] = [
            (["version"], 2),
            (["version"], True),
            (["version"], "1"),
            (["version"], ...),
            (["revision"], 0),
            (["revision"], True),
            (["revision"], "3"),
            (["revision"], 1.5),
            (["revision"], ...),
            (["time_zone"], ""),
            (["time_zone"], 5),
            (["missions"], ...),
            (["missions"], {"lo-a": []}),
            (["missions", 1], "lo-b"),
            (["missions", 1, "lo_id"], ""),
            (["missions", 1, "lo_id"], 5),
            (["missions", 1, "lo_id"], "lo-a"),
            (["missions", 1, "activity_ids"], ...),
            (["missions", 1, "activity_ids"], "a1"),
            (["missions", 1, "activity_ids"], ["a1", 2]),
            (["missions", 0, "removed_activity_ids"], "a3"),
            (["missions", 0, "removed_activity_ids"], [None]),
            (["missions", 0, "note"], 5),
            (["missions", 0, "note"], "a" * 281),
            # 141 emoji are 282 UTF-16 units, as Dart measures a string.
            (["missions", 0, "note"], "\U0001f600" * 141),
            (["missions", 0, "due_at"], 5),
            (["missions", 0, "due_at"], "2026-12-05T17:00:00"),
            (["removed_missions"], {"lo-c": []}),
            (["removed_missions", 0], "lo-c"),
            (["removed_missions", 0, "lo_id"], ""),
            (["removed_missions", 0, "activity_ids"], ["c1", 2]),
            (["removed_missions", 0, "shown_count"], 3),
            (["removed_missions", 0, "shown_count"], -1),
            (["removed_missions", 0, "shown_count"], True),
            (["removed_missions", 0, "shown_count"], ...),
        ]
        for path, value in refused:
            with self.subTest(path=path, value=value):
                self.assertIsNone(course_missions_preview(_with(path, value)))

    def test_what_the_app_reads_still_previews(self) -> None:
        read: List[Tuple[List[Any], Any]] = [
            (["time_zone"], ...),
            (["time_zone"], None),
            (["removed_missions"], ...),
            (["removed_missions"], []),
            (["missions", 0, "due_at"], ...),
            (["missions", 0, "removed_activity_ids"], ...),
            # 140 emoji are 280 UTF-16 units, the longest note the app takes.
            (["missions", 0, "note"], "\U0001f600" * 140),
            # The app reads an id twice in one Can-Do as once, and a removed
            # Can-Do may repeat a shown one.
            (["missions", 1, "activity_ids"], ["b1", "b1"]),
            (["removed_missions", 0, "lo_id"], "lo-a"),
            (["removed_missions", 0, "shown_count"], 0),
            (["removed_missions", 0, "shown_count"], 2),
            (["missions"], []),
        ]
        for path, value in read:
            with self.subTest(path=path, value=value):
                preview = course_missions_preview(_with(path, value))
                self.assertIsNotNone(preview)
                assert preview is not None
                self.assertEqual(set(preview), {"version", "revision", "missions"})

    def test_due_dates_as_dart_reads_them(self) -> None:
        for due_at, dart_reads in DUE_DATES:
            with self.subTest(due_at=due_at):
                preview = course_missions_preview(
                    _with(["missions", 0, "due_at"], due_at)
                )
                self.assertEqual(preview is not None, dart_reads)


class TestTeacherModePreview(unittest.TestCase):
    def test_only_the_pins(self) -> None:
        settings = {
            "enabled": True,
            "activities_to_unlock_topic": 2,
            "xp_to_complete_objective": 30,
            "pinned_activities_by_objective": {"lo-a": ["a1", "a2"], "lo-b": []},
        }
        self.assertEqual(
            teacher_mode_preview(settings),
            {"pinned_activities_by_objective": {"lo-a": ["a1", "a2"], "lo-b": []}},
        )

    def test_pins_read_as_the_app_reads_them(self) -> None:
        pins = {"lo-a": ["a1", 2, None, "a3"], "lo-b": "a1", "lo-c": None}
        self.assertEqual(
            teacher_mode_preview({"pinned_activities_by_objective": pins}),
            {"pinned_activities_by_objective": {"lo-a": ["a1", "a3"]}},
        )

    def test_settings_without_pins(self) -> None:
        self.assertEqual(teacher_mode_preview({"enabled": True}), {})
        self.assertEqual(
            teacher_mode_preview({"pinned_activities_by_objective": ["a1"]}), {}
        )


ROOM = "!course:d"
TEACHER = "@teacher:d"
MODERATOR = "@moderator:d"
CREATOR = "@creator:d"


def _event(event_type: str, sender: str, content: Dict[str, Any]) -> str:
    return json.dumps(
        {"type": event_type, "state_key": "", "sender": sender, "content": content}
    )


def _store(list_sender: str, list_content: Dict[str, Any]) -> Any:
    store = MagicMock()
    engine_module = MagicMock()
    engine_module.__name__ = "sqlite3"
    store.db_pool.engine.module = engine_module
    pins = {"pinned_activities_by_objective": {"lo-a": ["a1"]}, "enabled": True}
    course_list = _event("pangea.course_missions", list_sender, list_content)
    store.db_pool.execute = AsyncMock(
        return_value=[
            (ROOM, "pangea.course_missions", "", course_list),
            (
                ROOM,
                "pangea.teacher_mode",
                "",
                _event("pangea.teacher_mode", TEACHER, pins),
            ),
        ]
    )
    return store


def _api(room_version: RoomVersion, users: Dict[str, int]) -> Any:
    """The room's create event and power levels for the sender check; no
    members, for the membership summary."""
    create = SimpleNamespace(sender=CREATOR, content={}, room_version=room_version)
    power = SimpleNamespace(content={"users": users, "users_default": 0})

    async def get_room_state(
        room_id: str, event_filter: Optional[List[Tuple[str, str]]] = None
    ) -> Dict[Tuple[str, str], Any]:
        if event_filter is None:
            return {}
        return {("m.room.create", ""): create, ("m.room.power_levels", ""): power}

    api = MagicMock()
    api.get_room_state = AsyncMock(side_effect=get_room_state)
    return api


def _config() -> Any:
    config = MagicMock()
    config.room_preview_state_event_types = [
        "pangea.course_missions",
        "pangea.teacher_mode",
    ]
    return config


class TestPreviewedListSender(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _room_cache.clear()

    def tearDown(self) -> None:
        _room_cache.clear()

    async def _read(
        self, api: Any, list_sender: str, list_content: Dict[str, Any] = STORED_LIST
    ) -> Dict[str, Any]:
        rooms = await get_room_preview(
            [ROOM], api, _store(list_sender, list_content), _config()
        )
        return rooms[ROOM]

    async def test_a_course_admins_list_previews(self) -> None:
        api = _api(RoomVersions.V11, {CREATOR: 100, TEACHER: 100, MODERATOR: 50})
        room = await self._read(api, TEACHER)
        event = room["pangea.course_missions"]["default"]
        self.assertEqual(event["content"], PREVIEWED_LIST)
        self.assertEqual(event["sender"], TEACHER)
        self.assertEqual(
            room["pangea.teacher_mode"]["default"]["content"],
            {"pinned_activities_by_objective": {"lo-a": ["a1"]}},
        )

    async def test_a_list_from_anyone_else_is_no_list(self) -> None:
        api = _api(RoomVersions.V11, {CREATOR: 100, TEACHER: 100, MODERATOR: 50})
        room = await self._read(api, MODERATOR)
        self.assertEqual(room["pangea.course_missions"]["default"]["content"], {})
        # The pins are the app's to judge, whoever set them.
        self.assertEqual(
            room["pangea.teacher_mode"]["default"]["content"],
            {"pinned_activities_by_objective": {"lo-a": ["a1"]}},
        )

    async def test_a_creator_counts_where_the_room_gives_creators_power(
        self,
    ) -> None:
        # A version 12 room lists no power level for its creator.
        room = await self._read(_api(RoomVersions.V12, {TEACHER: 100}), CREATOR)
        self.assertEqual(
            room["pangea.course_missions"]["default"]["content"], PREVIEWED_LIST
        )
        _room_cache.clear()
        room = await self._read(_api(RoomVersions.V11, {TEACHER: 100}), CREATOR)
        self.assertEqual(room["pangea.course_missions"]["default"]["content"], {})

    async def test_a_malformed_list_is_no_list_without_a_state_read(self) -> None:
        api = _api(RoomVersions.V11, {TEACHER: 100})
        room = await self._read(api, TEACHER, _with(["revision"], 0))
        self.assertEqual(room["pangea.course_missions"]["default"]["content"], {})
        # Only the membership summary read the room's state.
        self.assertEqual(api.get_room_state.await_count, 1)

    async def test_a_cleared_list_stays_empty(self) -> None:
        api = _api(RoomVersions.V11, {TEACHER: 100})
        room = await self._read(api, TEACHER, {})
        self.assertEqual(room["pangea.course_missions"]["default"]["content"], {})
        self.assertEqual(api.get_room_state.await_count, 1)


if __name__ == "__main__":
    unittest.main()
