"""Each module failure reaches Sentry once, grouped by its own cause.

Synapse starts Sentry with the SDK's default logging integration, which turns
every log record at ERROR or above into a Sentry event of its own. A failure
the module already reports with an explicit capture is therefore logged below
ERROR, or Sentry gets it twice: once from the capture and once from the log
line, grouped by the log's format string rather than by its cause (SYNAPSE-DV
held every student-invitation failure under one "%s").
"""

from __future__ import annotations

import ast
import logging
import os
import unittest
from typing import Iterator, List, Optional, Sequence
from unittest.mock import patch

from synapse.api.errors import Codes, SynapseError

from synapse_pangea_chat.email_invite import course_missions
from synapse_pangea_chat.student_invitations import report

_PACKAGE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "synapse_pangea_chat",
)

# Calls that send a Sentry event, directly or through one of the module's
# reporting helpers.
_CAPTURES = {
    "capture_exception",
    "capture_message",
    "capture_event",
    "capture_throttled",
    "_capture_exception",
    "capture_read_failure",
    "report_failure",
    "report_problems",
    "_report",
}
_ERROR_METHODS = {"error", "exception", "critical"}


def _name(func: ast.expr) -> Optional[str]:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_error_log(call: ast.Call) -> bool:
    func = call.func
    if (
        not isinstance(func, ast.Attribute)
        or "log" not in ast.unparse(func.value).lower()
    ):
        return False
    if func.attr in _ERROR_METHODS:
        return True
    if func.attr == "log" and call.args:
        level = ast.unparse(call.args[0])
        return "ERROR" in level or "CRITICAL" in level
    return False


def _is_capture(call: ast.Call) -> bool:
    name = _name(call.func)
    if name in _CAPTURES:
        return True
    # The Can-Do migration's ``report(message, level, ...)``.
    return isinstance(call.func, ast.Name) and call.func.id == "report"


def _calls(stmts: Sequence[ast.stmt]) -> Iterator[ast.Call]:
    """The calls a block's own statements make. A nested block (an if or
    except body, a loop) is a path of its own and is checked by itself, so an
    error logged on one branch and a capture on another are not a pair."""
    stack: List[ast.AST] = []
    for stmt in stmts:
        if isinstance(stmt, ast.If) and "sentry" in ast.unparse(stmt.test):
            # ``if sentry_sdk is not None: capture`` is the same path.
            stack.extend(_calls(stmt.body))
            continue
        stack.extend(
            child
            for child in ast.iter_child_nodes(stmt)
            if not isinstance(child, (ast.stmt, ast.ExceptHandler, ast.Lambda))
        )
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Call):
            yield node
        stack.extend(
            child
            for child in ast.iter_child_nodes(node)
            if not isinstance(child, ast.Lambda)
        )


def _blocks(tree: ast.AST) -> Iterator[Sequence[ast.stmt]]:
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if isinstance(block, list) and block and isinstance(block[0], ast.stmt):
                yield block


def double_reports() -> List[str]:
    found = set()
    for folder, _dirs, files in os.walk(_PACKAGE):
        for filename in files:
            if not filename.endswith(".py"):
                continue
            path = os.path.join(folder, filename)
            with open(path, encoding="utf-8") as source:
                tree = ast.parse(source.read(), path)
            for block in _blocks(tree):
                calls = list(_calls(block))
                if not any(_is_capture(call) for call in calls):
                    continue
                for call in calls:
                    if _is_error_log(call):
                        relative = os.path.relpath(path, os.path.dirname(_PACKAGE))
                        found.add(f"{relative}:{call.lineno}")
    return sorted(found)


class TestNoDoubleReports(unittest.TestCase):
    def test_no_block_both_captures_and_logs_at_error(self) -> None:
        self.assertEqual(
            double_reports(),
            [],
            "these log at ERROR beside an explicit Sentry capture, so Sentry "
            "gets the failure twice; log them at WARNING",
        )


class TestStudentInvitationReport(unittest.TestCase):
    def test_one_event_named_by_its_cause_with_the_ids_beside_it(self) -> None:
        with (
            patch.object(report, "sentry_sdk") as sentry,
            self.assertLogs(report.logger, "WARNING") as logs,
        ):
            report.report_failure(
                "managed record power-level update",
                RuntimeError("DETAIL: student@example.com"),
                invitation="qpIFxBVcLongerId",
                room="!r:x",
            )
        sentry.capture_message.assert_called_once_with(
            "managed record power-level update failed (RuntimeError)",
            level="error",
            tags={},
            contexts={"pangea": {"invitation": "qpIFxBVc", "room": "!r:x"}},
        )
        sentry.capture_exception.assert_not_called()
        # Still in the server log, with its ids, below the logging
        # integration's event level.
        self.assertEqual([r.levelno for r in logs.records], [logging.WARNING])
        self.assertIn("invitation=qpIFxBVc room=!r:x", logs.output[0])
        self.assertNotIn("student@example.com", str(sentry.mock_calls))

    def test_two_causes_are_two_messages(self) -> None:
        with (
            patch.object(report, "sentry_sdk") as sentry,
            self.assertLogs(report.logger, "WARNING"),
        ):
            report.report_failure("graduation", ValueError(), room="!a:x")
            report.report_failure("graduation", ValueError(), room="!b:x")
            report.report_failure("account suspension", ValueError(), room="!a:x")
        messages = [c.args[0] for c in sentry.capture_message.call_args_list]
        self.assertEqual(
            messages,
            [
                "graduation failed (ValueError)",
                "graduation failed (ValueError)",
                "account suspension failed (ValueError)",
            ],
        )

    def test_a_matrix_error_carries_its_status_and_errcode(self) -> None:
        with (
            patch.object(report, "sentry_sdk") as sentry,
            self.assertLogs(report.logger, "WARNING") as logs,
        ):
            report.report_failure(
                "managed analytics share",
                SynapseError(403, "not for @someone:x", Codes.FORBIDDEN),
                room="!r:x",
            )
        sentry.capture_message.assert_called_once_with(
            "managed analytics share failed (SynapseError)",
            level="error",
            tags={"http_status": "403", "errcode": "M_FORBIDDEN"},
            contexts={"pangea": {"room": "!r:x"}},
        )
        self.assertIn("http_status=403 errcode=M_FORBIDDEN", logs.output[0])
        self.assertNotIn("@someone:x", str(sentry.mock_calls))


class TestCanDoListReports(unittest.TestCase):
    def test_a_problem_is_logged_below_error_and_captured_once(self) -> None:
        problem = course_missions.Problem(
            code="selection_all_gone", lo_id="lo-1", counts={"selected": 2}
        )
        with (
            patch.object(course_missions, "capture_message") as capture,
            self.assertLogs(course_missions.logger, "WARNING") as logs,
        ):
            course_missions.report_problems("quest-1", [problem])
        capture.assert_called_once()
        self.assertTrue(all(r.levelno < logging.ERROR for r in logs.records))

    def test_a_read_failure_is_logged_below_error_and_captured_once(self) -> None:
        error = course_missions.CourseMissionsError("quest_not_found", "gone")
        with (
            patch.object(course_missions, "capture_message") as capture,
            self.assertLogs(course_missions.logger, "WARNING") as logs,
        ):
            course_missions.capture_read_failure(error, "quest-1", room_id="!r:x")
        capture.assert_called_once()
        self.assertTrue(all(r.levelno < logging.ERROR for r in logs.records))
        self.assertIn("room_id=!r:x", logs.output[0])
