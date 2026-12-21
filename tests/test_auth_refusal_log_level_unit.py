"""A caller's failed sign-in is answered 403 and logged below ERROR.

Synapse's Sentry logging integration makes an event of every ERROR record, so
an expired or invalid access token logged at ERROR became a Sentry issue of
its own (SYNAPSE-BP, "Forbidden: 401: Access token has expired"). It is the
caller's condition, not a server fault, so the auth branch logs at INFO. The
branch catches only the auth errors: anything else still falls through to the
handler's unexpected-error branch and is reported there.
"""

from __future__ import annotations

import ast
import os
import unittest
from typing import Iterator, List, Set

from tests.test_sentry_single_report_unit import _PACKAGE, _is_error_log

_AUTH_ERRORS = {
    "MissingClientTokenError",
    "InvalidClientTokenError",
    "InvalidClientCredentialsError",
    "AuthError",
}


def _caught(handler: ast.ExceptHandler) -> Set[str]:
    node = handler.type
    names = node.elts if isinstance(node, ast.Tuple) else [node] if node else []
    return {ast.unparse(n).split(".")[-1] for n in names}


def _auth_handlers() -> Iterator[tuple[str, ast.ExceptHandler]]:
    for folder, _dirs, files in os.walk(_PACKAGE):
        for filename in files:
            if not filename.endswith(".py"):
                continue
            path = os.path.join(folder, filename)
            with open(path, encoding="utf-8") as source:
                tree = ast.parse(source.read(), path)
            relative = os.path.relpath(path, os.path.dirname(_PACKAGE))
            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler) and _caught(node) & {
                    "MissingClientTokenError",
                    "InvalidClientTokenError",
                }:
                    yield relative, node


class TestAuthRefusalLogLevel(unittest.TestCase):
    def test_handlers_exist(self) -> None:
        self.assertGreater(len(list(_auth_handlers())), 5)

    def test_no_auth_refusal_is_logged_at_error(self) -> None:
        found: List[str] = []
        for path, handler in _auth_handlers():
            for stmt in handler.body:
                for node in ast.walk(stmt):
                    if isinstance(node, ast.Call) and _is_error_log(node):
                        found.append(f"{path}:{node.lineno}")
        self.assertEqual(
            found,
            [],
            "these log a caller's failed sign-in at ERROR, which Sentry turns "
            "into an event; log them at INFO",
        )

    def test_auth_branches_catch_only_auth_errors(self) -> None:
        # So an unexpected error is never logged at INFO as a refusal.
        wide = [
            f"{path}:{handler.lineno}"
            for path, handler in _auth_handlers()
            if not _caught(handler) <= _AUTH_ERRORS
        ]
        self.assertEqual(wide, [])


if __name__ == "__main__":
    unittest.main()
