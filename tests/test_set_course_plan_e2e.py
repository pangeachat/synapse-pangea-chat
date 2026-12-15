"""Integration tests for the set_course_plan endpoint.

Uses ``BaseSynapseE2ETest`` to spin up a local Synapse + PostgreSQL instance
with the ``PangeaChat`` module loaded.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

import requests

from .base_e2e import BaseSynapseE2ETest

_COURSE_PLAN = "pangea.course_plan"
_CAN_DO_LIST_EVENT = "pangea.course_missions"
_NEW_LIST_ENTRIES = [
    {"lo_id": "lo-b", "activity_ids": ["act-b"]},
    {"lo_id": "lo-a", "activity_ids": ["act-a"]},
]


class _QuestCmsHandler(BaseHTTPRequestHandler):
    """Answers the two reads the new quest's Can-Do list is built from; any
    other quest is unknown, so its list cannot be built. While ``down`` is
    set, every read fails, as an unavailable CMS would."""

    down = False

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        code: int
        body: Dict[str, Any]
        if _QuestCmsHandler.down:
            code, body = 503, {"errors": [{"message": "unavailable"}]}
        elif (
            self.headers.get("Authorization")
            != "service-users API-Key test-cms-api-key"
        ):
            code, body = 401, {"errors": [{"message": "unauthorized"}]}
        elif path == "/api/quest-plans/quest-new":
            code, body = 200, {
                "id": "quest-new",
                "req": {"target_language": "es"},
                "res": {
                    "learning_objective_sequence": [
                        {"learning_objective": "lo-b"},
                        {"learning_objective": "lo-a"},
                    ]
                },
            }
        elif path == "/api/activities-v2":
            code, body = 200, {
                "docs": [
                    {
                        "id": f"row-{lo}",
                        "req": {},
                        "res": {"plan": {"activity_id": f"act-{lo}", "l2": "es"}},
                        "learningObjectiveRefs": [f"lo-{lo}"],
                        "hidden": False,
                        "visibility": "public",
                    }
                    for lo in ("a", "b")
                ]
            }
        else:
            code, body = 404, {"errors": [{"message": "not found"}]}
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestSetCoursePlanEndpoint(BaseSynapseE2ETest):
    """Tests for ``POST /_synapse/client/pangea/v1/set_course_plan``."""

    _cms: HTTPServer

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._cms = HTTPServer(("127.0.0.1", 0), _QuestCmsHandler)
        threading.Thread(target=cls._cms.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._cms.shutdown()
        cls._cms.server_close()
        super().tearDownClass()

    # ── helpers ──────────────────────────────────────────────────────

    def _call(self, body: Any, access_token: Optional[str]) -> requests.Response:
        headers = (
            {"Authorization": f"Bearer {access_token}"}
            if access_token is not None
            else {}
        )
        return requests.post(
            f"{self.server_url}/_synapse/client/pangea/v1/set_course_plan",
            json=body,
            headers=headers,
        )

    def _create_course_space(
        self,
        access_token: str,
        plan: Dict[str, Any],
        name: str = "Old course",
        topic: str = "Old text",
        can_do_list: Optional[Dict[str, Any]] = None,
    ) -> str:
        resp = requests.post(
            f"{self.server_url}/_matrix/client/v3/createRoom",
            json={
                "visibility": "private",
                "preset": "private_chat",
                "name": name,
                "topic": topic,
                "creation_content": {"type": "m.space"},
                "initial_state": [
                    {"type": _COURSE_PLAN, "state_key": "", "content": plan}
                ]
                + (
                    [
                        {
                            "type": _CAN_DO_LIST_EVENT,
                            "state_key": "",
                            "content": can_do_list,
                        }
                    ]
                    if can_do_list is not None
                    else []
                ),
            },
            headers={"Authorization": f"Bearer {access_token}"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["room_id"]

    def _admin_state(self, admin_token: str, room_id: str) -> Dict[tuple, Dict]:
        resp = requests.get(
            f"{self.server_url}/_synapse/admin/v1/rooms/{quote(room_id, safe='')}/state",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return {(e["type"], e["state_key"]): e for e in resp.json()["state"]}

    # ── tests ────────────────────────────────────────────────────────

    async def test_following_a_trimmed_quest_keeps_credit_and_can_be_undone(
        self,
    ) -> None:
        port = self._cms.server_address[1]
        await self.homeserver(
            module_config={"cms_base_url": f"http://127.0.0.1:{port}"}
        )
        (_, admin_token) = await self.new_user("op", admin=True)
        (_, teacher_token) = await self.new_user("teacher")
        old_list = {
            "version": 1,
            "revision": 1,
            "missions": [
                {"lo_id": "lo-a", "activity_ids": ["old-1", "act-a"], "note": "N"},
                {"lo_id": "lo-b", "activity_ids": ["old-2"]},
            ],
        }
        space = self._create_course_space(
            teacher_token,
            {"uuid": "quest-new", "l2": "es"},
            name="Course",
            topic="Text",
            can_do_list=old_list,
        )
        old_event = self._admin_state(admin_token, space)[(_CAN_DO_LIST_EVENT, "")]
        follow = {
            "room_id": space,
            "quest_id": "quest-new",
            "expected_quest_id": "quest-new",
            "title": "Course",
            "description": "Text",
            "replace_copy_event_id": old_event["event_id"],
            "keep_progress": True,
        }

        resp = self._call(follow, admin_token)

        self.assertEqual(resp.status_code, 200, resp.text)
        report = resp.json()["can_do_list"]
        self.assertTrue(report["nothing_lost"], report)
        # The fake library lists act-a and act-b only: today lo-a shows act-a
        # and lo-b shows nothing; after, each shows its quest's activity.
        self.assertEqual(
            report["totals"],
            {
                "entries": 2,
                "shown_before": 1,
                "shown_after": 2,
                "moved_to_removed": 2,
                "empty_before": 1,
                "empty_after": 0,
            },
        )
        self.assertEqual(resp.json()["changes"], [_CAN_DO_LIST_EVENT])
        merged_event = self._admin_state(admin_token, space)[(_CAN_DO_LIST_EVENT, "")]
        self.assertEqual(
            merged_event["content"],
            {
                "version": 1,
                "revision": 2,
                "missions": [
                    {
                        "lo_id": "lo-a",
                        "activity_ids": ["act-a"],
                        "removed_activity_ids": ["old-1"],
                        "note": "N",
                    },
                    {
                        "lo_id": "lo-b",
                        "activity_ids": ["act-b"],
                        "removed_activity_ids": ["old-2"],
                    },
                ],
            },
        )

        # The merged list carries removals, a field Content Studio writes: a
        # second plain replacement of it needs the room named.
        again = {**follow, "replace_copy_event_id": merged_event["event_id"]}
        resp = self._call(again, admin_token)
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(resp.json()["code"], "teacher_list")

        # Undo: the earlier list comes back as it was, one revision up.
        undo = {
            **follow,
            "replace_copy_event_id": merged_event["event_id"],
            "restore_copy_event_id": old_event["event_id"],
        }
        del undo["keep_progress"]
        resp = self._call(undo, admin_token)
        self.assertEqual(resp.status_code, 200, resp.text)
        restored = self._admin_state(admin_token, space)[(_CAN_DO_LIST_EVENT, "")]
        self.assertEqual(restored["content"], {**old_list, "revision": 3})

        # Undoing again names a list the course no longer holds: refused.
        resp = self._call(undo, admin_token)
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(resp.json()["current_copy_event_id"], restored["event_id"])

    async def test_operator_switches_a_course_plan_as_the_teacher(self) -> None:
        port = self._cms.server_address[1]
        await self.homeserver(
            module_config={"cms_base_url": f"http://127.0.0.1:{port}"}
        )
        (operator_id, admin_token) = await self.new_user("op", admin=True)
        (teacher_id, teacher_token) = await self.new_user("teacher")

        space = self._create_course_space(
            teacher_token, {"uuid": "quest-old", "l2": "es"}
        )
        before = self._admin_state(admin_token, space)
        switch = {
            "room_id": space,
            "quest_id": "quest-new",
            "expected_quest_id": "quest-old",
            "title": "New course",
            "description": "New text",
        }

        # Only server admins may call it.
        self.assertEqual(self._call(switch, None).status_code, 401)
        self.assertEqual(self._call(switch, teacher_token).status_code, 403)

        # A malformed request and a room with no course plan are refused.
        resp = self._call({**switch, "room_id": "not-a-room"}, admin_token)
        self.assertEqual(resp.status_code, 400, resp.text)
        plain_room = await self.create_private_room(teacher_token)
        resp = self._call({**switch, "room_id": plain_room}, admin_token)
        self.assertEqual(resp.status_code, 404, resp.text)

        # A space that no longer points where the operator expects is left alone.
        resp = self._call({**switch, "expected_quest_id": "stale"}, admin_token)
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(resp.json()["current_quest_id"], "quest-old")

        # A dry run names the sender, reports the current name and topic and
        # the Can-Do list it would write, and writes nothing.
        all_four = [_CAN_DO_LIST_EVENT, _COURSE_PLAN, "m.room.name", "m.room.topic"]
        first_list: Dict[str, Any] = {
            "built": True,
            "previous_revision": None,
            "revision": 1,
            "missions": 2,
            # The new quest selects nothing: each entry pins its ranked ten.
            "problems": {"selection_unset": 2},
        }
        resp = self._call({**switch, "dry_run": True}, admin_token)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["sender"], teacher_id)
        self.assertEqual(resp.json()["previous_name"], "Old course")
        self.assertEqual(resp.json()["previous_topic"], "Old text")
        self.assertEqual(resp.json()["changes"], all_four)
        self.assertEqual(resp.json()["can_do_list"], first_list)
        self.assertFalse(resp.json()["changed"])
        state = self._admin_state(admin_token, space)
        self.assertEqual(state[(_COURSE_PLAN, "")]["content"]["uuid"], "quest-old")
        self.assertEqual(state[("m.room.name", "")]["content"]["name"], "Old course")
        self.assertNotIn((_CAN_DO_LIST_EVENT, ""), state)

        # The real write: new quest, same language, the quest's title and
        # description, all sent as the teacher.
        resp = self._call(switch, admin_token)
        self.assertEqual(resp.status_code, 200, resp.text)
        written_list_event_id = resp.json().pop("can_do_list_event_id")
        self.assertEqual(
            {k: v for k, v in resp.json().items() if k != "can_do_list_event_id"},
            {
                "room_id": space,
                "previous_quest_id": "quest-old",
                "quest_id": "quest-new",
                "previous_name": "Old course",
                "previous_topic": "Old text",
                "changes": all_four,
                "can_do_list": first_list,
                "sender": teacher_id,
                "changed": True,
                "dry_run": False,
            },
        )
        after = self._admin_state(admin_token, space)
        can_do_list_event = after[(_CAN_DO_LIST_EVENT, "")]
        # The answer names the list event it wrote, for an undo line.
        self.assertEqual(written_list_event_id, can_do_list_event["event_id"])
        self.assertEqual(
            can_do_list_event["content"],
            {"version": 1, "revision": 1, "missions": _NEW_LIST_ENTRIES},
        )
        self.assertEqual(can_do_list_event["sender"], teacher_id)
        plan = after[(_COURSE_PLAN, "")]
        self.assertEqual(plan["content"], {"uuid": "quest-new", "l2": "es"})
        self.assertEqual(plan["sender"], teacher_id)
        name = after[("m.room.name", "")]
        self.assertEqual(name["content"], {"name": "New course"})
        self.assertEqual(name["sender"], teacher_id)
        topic = after[("m.room.topic", "")]["content"]
        self.assertEqual(topic["topic"], "New text")
        self.assertEqual(topic["m.topic"], {"m.text": [{"body": "New text"}]})

        # Nobody joined and nobody's power changed.
        self.assertNotIn(("m.room.member", operator_id), after)
        self.assertEqual(
            after[("m.room.power_levels", "")]["content"],
            before[("m.room.power_levels", "")]["content"],
        )

        # Running it again once it has landed reports unchanged.
        resp = self._call({**switch, "expected_quest_id": "quest-new"}, admin_token)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertFalse(resp.json()["changed"])
        self.assertEqual(resp.json()["changes"], [])

        # The legacy plan-id spelling is read, then normalised to uuid. Passing
        # the teacher's own name back as the title keeps it. The course space's
        # Can-Do list is replaced at one revision above the old one.
        legacy = self._create_course_space(
            teacher_token,
            {"course_plan_id": "legacy-old", "l2": "fr"},
            name="Period 3",
            can_do_list={"version": 1, "revision": 3, "missions": []},
        )
        resp = self._call(
            {
                **switch,
                "room_id": legacy,
                "expected_quest_id": "legacy-old",
                "title": "Period 3",
            },
            admin_token,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            resp.json()["changes"], [_CAN_DO_LIST_EVENT, _COURSE_PLAN, "m.room.topic"]
        )
        legacy_state = self._admin_state(admin_token, legacy)
        self.assertEqual(
            legacy_state[(_CAN_DO_LIST_EVENT, "")]["content"],
            {"version": 1, "revision": 4, "missions": _NEW_LIST_ENTRIES},
        )
        self.assertEqual(
            legacy_state[(_COURSE_PLAN, "")]["content"],
            {"uuid": "quest-new", "l2": "fr"},
        )
        self.assertEqual(
            legacy_state[("m.room.name", "")]["content"]["name"], "Period 3"
        )

        # With the CMS down, the switch is refused with the reason and nothing
        # is written: an empty Can-Do list would put the shared quest in place
        # of the course's own. Sending it again once the CMS answers moves it.
        unbuilt = self._create_course_space(
            teacher_token,
            {"uuid": "quest-old", "l2": "es"},
            can_do_list={"version": 1, "revision": 2, "missions": []},
        )
        _QuestCmsHandler.down = True
        try:
            resp = self._call({**switch, "room_id": unbuilt}, admin_token)
        finally:
            _QuestCmsHandler.down = False
        self.assertEqual(resp.status_code, 502, resp.text)
        self.assertEqual(resp.json()["code"], "cms_unavailable")
        unbuilt_state = self._admin_state(admin_token, unbuilt)
        self.assertEqual(
            unbuilt_state[(_CAN_DO_LIST_EVENT, "")]["content"],
            {"version": 1, "revision": 2, "missions": []},
        )
        self.assertEqual(
            unbuilt_state[(_COURSE_PLAN, "")]["content"]["uuid"], "quest-old"
        )
        resp = self._call({**switch, "room_id": unbuilt}, admin_token)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            self._admin_state(admin_token, unbuilt)[(_CAN_DO_LIST_EVENT, "")][
                "content"
            ],
            {"version": 1, "revision": 3, "missions": _NEW_LIST_ENTRIES},
        )

        # With only a student left, nobody can send the event: refused,
        # and nobody is promoted to make it writable. (A room every local
        # member has left has no current state, so it reads as 404.)
        (student_id, student_token) = await self.new_user("student")
        orphan = self._create_course_space(
            teacher_token, {"uuid": "quest-old", "l2": "es"}
        )
        orphan_path = (
            f"{self.server_url}/_matrix/client/v3/rooms/{quote(orphan, safe='')}"
        )
        steps: List[Tuple[str, str, Dict[str, Any]]] = [
            (f"{orphan_path}/invite", teacher_token, {"user_id": student_id}),
            (f"{orphan_path}/join", student_token, {}),
        ]
        for url, token, body in steps:
            step = requests.post(
                url, json=body, headers={"Authorization": f"Bearer {token}"}
            )
            self.assertEqual(step.status_code, 200, step.text)
        self.step_down(orphan, teacher_token)
        step = requests.post(
            f"{orphan_path}/leave",
            json={},
            headers={"Authorization": f"Bearer {teacher_token}"},
        )
        self.assertEqual(step.status_code, 200, step.text)
        orphan_before = self._admin_state(admin_token, orphan)
        resp = self._call({**switch, "room_id": orphan}, admin_token)
        self.assertEqual(resp.status_code, 409, resp.text)
        orphan_after = self._admin_state(admin_token, orphan)
        self.assertEqual(
            orphan_after[(_COURSE_PLAN, "")]["content"]["uuid"], "quest-old"
        )
        self.assertEqual(
            orphan_after[("m.room.name", "")]["content"]["name"], "Old course"
        )
        self.assertNotIn((_CAN_DO_LIST_EVENT, ""), orphan_after)
        self.assertEqual(
            orphan_after[("m.room.power_levels", "")]["content"],
            orphan_before[("m.room.power_levels", "")]["content"],
        )
