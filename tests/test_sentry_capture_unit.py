"""The throttled Sentry report and the safety pipeline's failure report."""

from __future__ import annotations

import unittest

from synapse_pangea_chat import sentry_capture
from synapse_pangea_chat.moderation.log_safety import report_failure

from .sentry_doubles import capture_sentry


class CaptureThrottledTest(unittest.TestCase):
    def test_one_reason_is_sent_once_per_window(self) -> None:
        sent = capture_sentry(self)
        now = [100.0]

        def send(reason: str) -> bool:
            return sentry_capture.capture_throttled(
                reason,
                "fixed text",
                level="error",
                every_seconds=60,
                clock=lambda: now[0],
            )

        self.assertTrue(send("a"))
        self.assertFalse(send("a"))
        self.assertTrue(send("b"))
        now[0] += 60
        self.assertTrue(send("a"))
        self.assertEqual([s["reason"] for s in sent], ["a", "b", "a"])
        self.assertEqual(sent[0]["tags"], {"reason": "a"})


class ReportFailureTest(unittest.TestCase):
    def test_carries_the_type_and_site_never_the_message(self) -> None:
        sent = capture_sentry(self)
        try:
            raise ValueError("learner text and @user:example.test")
        except ValueError as exc:
            report_failure("x.y", "something failed", exc, counts={"n": 2})
        [event] = sent
        self.assertEqual(event["message"], "something failed")
        self.assertEqual(event["level"], "error")
        self.assertEqual(event["context"], {"n": 2})
        self.assertEqual(event["tags"]["error_type"], "ValueError")
        self.assertTrue(event["tags"]["error_site"].startswith("test_sentry_capture"))
        self.assertNotIn("learner", repr(event))
        self.assertNotIn("@user", repr(event))

    def test_without_an_exception_sends_the_reason_only(self) -> None:
        sent = capture_sentry(self)
        report_failure("x.z", "gave up", level="warning")
        self.assertEqual(sent[0]["tags"], {"reason": "x.z"})
        self.assertEqual(sent[0]["level"], "warning")
