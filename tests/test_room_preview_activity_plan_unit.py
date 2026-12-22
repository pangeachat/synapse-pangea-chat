"""The activity plan's preview projection: the reference keys and the play choice, nothing else."""

from __future__ import annotations

import unittest
from typing import Any, Dict

from synapse_pangea_chat.room_preview.get_room_preview import (
    _filter_activity_plan_content,
)

REFERENCE = {
    "activity_id": "act-123",
    "version_id": "0123456789abcdef0123456789abcdef",
    "source_course_id": "!course:my.domain.name",
}
BODY = {"title": "Weekly standup", "description": "Sync", "goals": ["a"]}


def _event(content: Dict[str, Any]) -> Dict[str, Any]:
    return {"type": "pangea.activity_plan", "state_key": "", "content": content}


class TestActivityPlanProjection(unittest.TestCase):
    def test_play_level_is_projected(self) -> None:
        for level in ("easy", "medium", "hard"):
            out = _filter_activity_plan_content(
                _event({**REFERENCE, "play_level": level, **BODY})
            )
            self.assertEqual(out["content"], {**REFERENCE, "play_level": level})

    def test_goal_xp_and_can_do_are_projected(self) -> None:
        for can_do in ("6a1f", None):
            session = {"play_level": "hard", "goal_xp": 150, "can_do_id": can_do}
            out = _filter_activity_plan_content(
                _event({**REFERENCE, **session, **BODY})
            )
            self.assertEqual(out["content"], {**REFERENCE, **session})

    def test_plan_without_play_level_projects_as_before(self) -> None:
        out = _filter_activity_plan_content(_event({**REFERENCE, **BODY}))
        self.assertEqual(out["content"], REFERENCE)
        self.assertNotIn("play_level", out["content"])

    def test_body_keys_are_still_stripped(self) -> None:
        out = _filter_activity_plan_content(
            _event({**REFERENCE, "play_level": "hard", **BODY})
        )
        for leaked in BODY:
            self.assertNotIn(leaked, out["content"])

    def test_input_event_is_not_mutated(self) -> None:
        event = _event({**REFERENCE, "play_level": "hard", **BODY})
        _filter_activity_plan_content(event)
        self.assertIn("title", event["content"])


if __name__ == "__main__":
    unittest.main()
