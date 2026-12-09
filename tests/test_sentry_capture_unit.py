"""The throttled Sentry report and the safety pipeline's failure report."""

from __future__ import annotations

import logging
import unittest
from typing import Any, Dict, List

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


class RealSdkBreadcrumbTest(unittest.TestCase):
    maxDiff = 200

    """Against the real SDK, where it is installed (a Synapse extra): the log
    lines before a throttled report name ids, and the logging integration
    would attach them to the event as breadcrumbs."""

    def setUp(self) -> None:
        try:
            import sentry_sdk  # type: ignore[import-not-found]
        except ImportError:
            self.skipTest("sentry-sdk is not installed")
        self.sentry_sdk = sentry_sdk
        self.events: List[Dict[str, Any]] = []

        def keep(event: Dict[str, Any], _hint: Any) -> None:
            self.events.append(event)
            return None

        sentry_sdk.init(
            dsn="https://key@o0.ingest.sentry.io/0",
            before_send=keep,
            default_integrations=True,
        )
        self.addCleanup(lambda: sentry_sdk.init(dsn=None))
        sentry_capture.reset_throttle()
        self.addCleanup(sentry_capture.reset_throttle)

    def _breadcrumbs(self, event: Dict[str, Any]) -> List[Any]:
        crumbs = event.get("breadcrumbs") or {}
        return list(crumbs.get("values", []) if isinstance(crumbs, dict) else crumbs)

    def test_a_throttled_report_carries_no_breadcrumbs(self) -> None:
        log = logging.getLogger("synapse.modules.synapse_pangea_chat.test")
        log.warning("safety incident mod:$secret lost")
        # The same line as the logging integration would record it, whatever
        # this SDK version's integration does with a test logger.
        self.sentry_sdk.add_breadcrumb(
            category="log", level="warning", message="safety incident mod:$secret lost"
        )
        sentry_capture.capture_throttled(
            "safety.incident.lost", "lost", level="error", every_seconds=60
        )
        (event,) = self.events
        self.assertEqual(self._breadcrumbs(event), [])
        # No attached stack either: its frames carry the callers' values.
        self.assertFalse(event.get("threads", {}).get("values"), "a stack was sent")
        self.assertNotIn("stacktrace", event)
        self.assertNotIn("$secret", repr(event), "the id reached the event")
        self.assertEqual(event["tags"]["reason"], "safety.incident.lost")
        self.assertEqual(event["level"], "error")
        # The scope outside the report keeps its breadcrumbs.
        sentry_capture.capture_message("other", level="error")
        self.assertIn("$secret", repr(self._breadcrumbs(self.events[-1])))
