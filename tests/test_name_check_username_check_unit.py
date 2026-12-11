"""Unit tests for the sign-up username page's live check
(`name_checks.username_check`)."""

from __future__ import annotations

import pathlib
import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import synapse
from synapse.api.errors import SynapseError
from synapse.handlers.sso import USERNAME_MAPPING_SESSION_COOKIE_NAME

from synapse_pangea_chat.name_checks.hook import NameChecker
from synapse_pangea_chat.name_checks.username_check import (
    CHECKS_PER_WINDOW,
    SessionRateLimiter,
    UsernameCheck,
)

from .test_name_check_unit import _checker, _scores

MODULE = "synapse_pangea_chat.name_checks.username_check"
LIVE_SESSION = "live-session"


class FakeSsoHandler:
    fail_with: Optional[BaseException] = None

    def get_mapping_session(self, session_id: str) -> object:
        if self.fail_with is not None:
            raise self.fail_with
        if session_id != LIVE_SESSION:
            raise SynapseError(400, "unknown session")
        return object()


class FakeRequest:
    def __init__(self, username: Optional[str], session: Optional[str]) -> None:
        self.args: Dict[bytes, List[bytes]] = (
            {b"username": [username.encode()]} if username is not None else {}
        )
        self._session = session

    def getCookie(self, name: bytes) -> Optional[bytes]:
        if name == b"username_mapping_session" and self._session:
            return self._session.encode()
        return None


def _resource(
    checker: NameChecker, sso: Optional[FakeSsoHandler] = None
) -> UsernameCheck:
    handler = sso or FakeSsoHandler()
    hs = SimpleNamespace(get_sso_handler=lambda: handler)
    api = SimpleNamespace(_hs=hs, server_name="example.test")
    return UsernameCheck(api, checker)  # type: ignore[arg-type]


def _calls(checker: NameChecker) -> List[str]:
    return checker._moderate.calls  # type: ignore[attr-defined]


async def _ask(
    resource: UsernameCheck,
    username: Optional[str] = "ana_b",
    session: Optional[str] = LIVE_SESSION,
) -> Tuple[int, Any]:
    with patch(f"{MODULE}.respond_with_json") as respond:
        await resource._async_render_GET(FakeRequest(username, session))  # type: ignore[arg-type]
    respond.assert_called_once()
    _, code, body = respond.call_args.args
    return code, body


class TestUsernameCheck(unittest.IsolatedAsyncioTestCase):
    async def test_clean_username_is_allowed(self) -> None:
        self.assertEqual(
            await _ask(_resource(_checker(_scores()))), (200, {"allowed": True})
        )

    async def test_refused_username_says_only_refused(self) -> None:
        code, body = await _ask(_resource(_checker(_scores(sexual=0.9))))
        self.assertEqual((code, body), (200, {"allowed": False}))

    async def test_outage_allows(self) -> None:
        self.assertEqual(
            await _ask(_resource(_checker(None))), (200, {"allowed": True})
        )

    async def test_no_session_cookie_is_refused_unchecked(self) -> None:
        checker = _checker(_scores(sexual=0.9))
        code, _ = await _ask(_resource(checker), session=None)
        self.assertEqual(code, 400)
        self.assertEqual(checker._moderate.calls, [])  # type: ignore[attr-defined]

    async def test_unknown_session_is_refused_unchecked(self) -> None:
        checker = _checker(_scores())
        code, _ = await _ask(_resource(checker), session="expired")
        self.assertEqual(code, 400)
        self.assertEqual(checker._moderate.calls, [])  # type: ignore[attr-defined]

    async def test_missing_username_is_400(self) -> None:
        code, _ = await _ask(_resource(_checker(_scores())), username=None)
        self.assertEqual(code, 400)

    async def test_rate_limited_per_session(self) -> None:
        checker = _checker(_scores())
        resource = _resource(checker)
        for _ in range(CHECKS_PER_WINDOW):
            self.assertEqual((await _ask(resource))[0], 200)
        checked = len(_calls(checker))
        code, body = await _ask(resource)
        self.assertEqual((code, body["errcode"]), (429, "M_LIMIT_EXCEEDED"))
        self.assertEqual(len(_calls(checker)), checked)

    async def test_a_username_synapse_cannot_register_is_400_unchecked(
        self,
    ) -> None:
        for username in ("Ana_B", "ana b", "ana#b", "", "a" * 250):
            with self.subTest(username=username[:20]):
                checker = _checker(_scores())
                code, body = await _ask(_resource(checker), username=username)
                self.assertEqual((code, body["errcode"]), (400, "M_INVALID_USERNAME"))
                self.assertEqual(_calls(checker), [])

    async def test_longest_registrable_username_is_checked(self) -> None:
        # "@" + localpart + ":example.test" is exactly 255 characters.
        username = "a" * (255 - len("@:example.test"))
        self.assertEqual(
            await _ask(_resource(_checker(_scores())), username=username),
            (200, {"allowed": True}),
        )

    async def test_unexpected_error_answers_500_and_reports(self) -> None:
        sso = FakeSsoHandler()
        sso.fail_with = RuntimeError("synapse changed")
        with patch(f"{MODULE}.report_failure") as report:
            code, body = await _ask(_resource(_checker(_scores()), sso))
        self.assertEqual((code, body["errcode"]), (500, "M_UNKNOWN"))
        self.assertEqual(report.call_args.args[0], "name_check_username_page_failed")


class TestSessionRateLimiter(unittest.TestCase):
    def test_limit_resets_after_the_window(self) -> None:
        limiter = SessionRateLimiter(limit=2, window=60)
        self.assertFalse(limiter.limited("s", 0))
        self.assertFalse(limiter.limited("s", 1))
        self.assertTrue(limiter.limited("s", 2))
        self.assertFalse(limiter.limited("other", 2))
        self.assertFalse(limiter.limited("s", 62))

    def test_quiet_sessions_are_swept(self) -> None:
        limiter = SessionRateLimiter(limit=2, window=60)
        limiter.limited("old", 0)
        limiter.limited("new", 200)
        self.assertNotIn("old", limiter._log)


class TestPinnedSsoSession(unittest.TestCase):
    """The endpoint reads Synapse's username-page session: the cookie's name
    and path, and `get_mapping_session`'s 400 for an unknown or expired
    session, which is what keeps the check to callers in a sign-up. Read as
    source, as `test_name_check_unit`'s pins are."""

    def test_session_cookie_and_lookup(self) -> None:
        self.assertEqual(
            USERNAME_MAPPING_SESSION_COOKIE_NAME, b"username_mapping_session"
        )
        sso = (pathlib.Path(synapse.__file__).parent / "handlers/sso.py").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            'b"%s=%s; path=/"\n'
            "            % (USERNAME_MAPPING_SESSION_COOKIE_NAME, "
            'session_id.encode("ascii"))',
            sso,
        )
        self.assertIn(
            "    def get_mapping_session(self, session_id: str) -> "
            "UsernameMappingSession:",
            sso,
        )
        self.assertIn('        raise SynapseError(400, "unknown session")\n', sso)
