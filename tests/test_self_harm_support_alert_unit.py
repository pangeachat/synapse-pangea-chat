"""A possible self-harm message in a chat no course owns reaches Pangea's
team (synapse#444): the bot posts it once, marked as AI moderation, into its
one direct message with the support account."""

from __future__ import annotations

import unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock, patch

from synapse_pangea_chat.moderation.incidents import (
    ACTION_PRESERVED,
    SOURCE_MODERATION,
    Incident,
)
from synapse_pangea_chat.moderation.support_alert import (
    AI_MODERATION_KEY,
    SelfHarmSupportAlert,
)

BOT = "@bot:hs"
SUPPORT = "@support:hs"
ALERTS = "!alerts:hs"
TEXT = "i want to hurt myself"


def _incident(incident_id: str = "mod:$e", sender: str = "@student:hs") -> Incident:
    return Incident(
        incident_id=incident_id,
        source=SOURCE_MODERATION,
        action=ACTION_PRESERVED,
        outcome=None,
        subject_id=sender,
        reporter_id=None,
        room_id="!dm:hs",
        event_id="$e",
        course_ids=None,
        categories=("self_harm",),
        self_harm=True,
        rule=None,
        top_score=0.9,
        text=TEXT,
        reason=None,
        created_ms=1,
        updated_ms=1,
    )


class _Api:
    def __init__(self) -> None:
        self._hs = MagicMock()
        self.jobs: List[Any] = []
        self.sent: List[Dict[str, Any]] = []
        self.fail = False

    def run_as_background_process(self, desc: str, func: Any, *args: Any) -> None:
        self.jobs.append(func(*args))

    async def background(self) -> None:
        while self.jobs:
            await self.jobs.pop(0)

    async def create_and_send_event_into_room(self, event: Dict[str, Any]) -> Any:
        if self.fail:
            raise RuntimeError("send failed")
        self.sent.append(event)


class SupportAlertTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.api = _Api()
        self.rooms: List[Tuple[str, str]] = []

        async def ensure_dm(first: str, second: str) -> str:
            self.rooms.append((first, second))
            return ALERTS

        self.alert = SelfHarmSupportAlert(self.api, ensure_dm, sender=BOT, team=SUPPORT)

    async def notify(self, incident: Optional[Incident] = None) -> None:
        self.alert.notify(incident or _incident())
        await self.api.background()

    async def test_one_marked_message_per_incident_in_the_one_room(self) -> None:
        await self.notify()
        await self.notify()  # the same incident resolved again
        await self.notify(_incident("mod:$f"))
        self.assertEqual(self.rooms, [(BOT, SUPPORT)])  # found once, then cached
        self.assertEqual(len(self.api.sent), 2)
        event = self.api.sent[0]
        self.assertEqual((event["room_id"], event["sender"]), (ALERTS, BOT))
        content = event["content"]
        self.assertTrue(
            content["body"].startswith(
                "AI moderation: possible self-harm in a direct message"
            )
        )
        for part in ("@student:hs", "!dm:hs", "mod:$e", TEXT):
            self.assertIn(part, content["body"])
        self.assertEqual(
            content[AI_MODERATION_KEY],
            {
                "kind": "self_harm",
                "incident_id": "mod:$e",
                "room_id": "!dm:hs",
                "sender": "@student:hs",
            },
        )

    async def test_a_failure_is_reported_without_text_and_tried_again(self) -> None:
        self.api.fail = True
        target = "synapse_pangea_chat.moderation.support_alert.report_failure"
        with patch(target) as report:
            await self.notify()
        report.assert_called_once()
        self.assertNotIn(TEXT, repr(report.call_args))
        self.api.fail = False
        await self.notify()
        self.assertEqual(len(self.api.sent), 1)

    async def test_the_alert_senders_own_message_never_alerts(self) -> None:
        await self.notify(_incident(sender=BOT))
        self.assertEqual(self.api.sent, [])


if __name__ == "__main__":
    unittest.main()
