"""Unit tests for the sign-up username page's live check
(`name_checks.username_check`)."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

from synapse.api.errors import SynapseError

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
    def get_mapping_session(self, session_id: str) -> object:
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


def _resource(checker: NameChecker) -> UsernameCheck:
    hs = SimpleNamespace(get_sso_handler=FakeSsoHandler)
    return UsernameCheck(SimpleNamespace(_hs=hs), checker)  # type: ignore[arg-type]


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
        resource = _resource(_checker(_scores()))
        for _ in range(CHECKS_PER_WINDOW):
            self.assertEqual((await _ask(resource))[0], 200)
        code, body = await _ask(resource)
        self.assertEqual((code, body["errcode"]), (429, "M_LIMIT_EXCEEDED"))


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
