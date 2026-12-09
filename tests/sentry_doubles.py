"""Records what the module would send to Sentry, for the length of one test."""

from __future__ import annotations

import unittest
from typing import Any, Dict, List
from unittest.mock import patch

from synapse_pangea_chat import sentry_capture


def capture_sentry(test: unittest.TestCase) -> List[Dict[str, Any]]:
    """Every ``capture_message`` the module makes during ``test``, as
    ``{"message", "level", "tags", "context", "reason"}``. The throttle starts
    empty, so an earlier test's report cannot hide this one's."""
    sent: List[Dict[str, Any]] = []

    def record(
        message: str,
        *,
        level: str,
        tags=None,
        context=None,
        without_breadcrumbs: bool = False,
    ) -> None:
        tags = dict(tags or {})
        sent.append(
            {
                "message": message,
                "level": level,
                "tags": tags,
                "context": dict(context or {}),
                "reason": tags.get("reason"),
                "without_breadcrumbs": without_breadcrumbs,
            }
        )

    sentry_capture.reset_throttle()
    patcher = patch.object(sentry_capture, "capture_message", record)
    patcher.start()
    test.addCleanup(patcher.stop)
    test.addCleanup(sentry_capture.reset_throttle)
    return sent
