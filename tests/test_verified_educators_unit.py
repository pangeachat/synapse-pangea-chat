"""Whether an account is a verified educator, asked of the CMS by the
addresses Synapse has confirmed on it (pangeachat/.github#799, educators
doc "Only when verified"): the only gate on making a course Protected."""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock, patch

from synapse_pangea_chat.config import PangeaChatConfig
from synapse_pangea_chat.student_invitations.verified_educators import (
    VerificationUnavailable,
    VerifiedEducators,
)

MODULE = "synapse_pangea_chat.student_invitations.verified_educators"
USER = "@teacher:x"


def _threepid(address: str, validated: bool = True, medium: str = "email") -> Any:
    return SimpleNamespace(
        medium=medium, address=address, validated_at=1 if validated else None
    )


def _educators(threepids: List[Any], key: str = "key") -> VerifiedEducators:
    api: Any = MagicMock()
    api._hs.get_datastores.return_value.main.user_get_threepids = AsyncMock(
        return_value=threepids
    )
    config = PangeaChatConfig(cms_base_url="http://cms.test/", cms_service_api_key=key)
    return VerifiedEducators(api, config)


def _answer(code: int, payload: Any) -> AsyncMock:
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return AsyncMock(return_value=(code, raw))


class TestVerifiedEducators(unittest.IsolatedAsyncioTestCase):
    async def test_a_verified_confirmed_address_is_a_verified_educator(self):
        ask = _answer(200, {"verified": True, "granted_at": "2026-11-01"})
        educators = _educators(
            [
                _threepid("T@School.org "),
                _threepid("unconfirmed@x.org", validated=False),
                _threepid("+15550000", medium="msisdn"),
            ]
        )
        with patch(f"{MODULE}.cms_request", ask):
            self.assertTrue(await educators.is_verified(USER))
        ask.assert_awaited_once()
        method, url, headers = ask.await_args.args[1:4]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "http://cms.test/api/contacts/verified")
        self.assertEqual(
            headers.getRawHeaders("Authorization"), ["service-users API-Key key"]
        )
        # Only the addresses Synapse confirmed are asked about.
        self.assertEqual(ask.await_args.kwargs["body"], {"emails": ["T@School.org"]})

    async def test_not_verified_when_the_cms_says_no(self):
        with patch(f"{MODULE}.cms_request", _answer(200, {"verified": False})):
            self.assertFalse(await _educators([_threepid("t@x.org")]).is_verified(USER))

    async def test_no_confirmed_address_is_not_verified_without_asking(self):
        ask = _answer(200, {"verified": True})
        with patch(f"{MODULE}.cms_request", ask):
            educators = _educators([_threepid("t@x.org", validated=False)])
            self.assertFalse(await educators.is_verified(USER))
        ask.assert_not_awaited()

    async def test_more_than_twenty_addresses_are_asked_in_turns(self):
        answers = [
            (200, json.dumps({"verified": False}).encode()),
            (200, json.dumps({"verified": True}).encode()),
        ]
        ask = AsyncMock(side_effect=answers)
        educators = _educators([_threepid(f"a{i}@x.org") for i in range(25)])
        with patch(f"{MODULE}.cms_request", ask):
            self.assertTrue(await educators.is_verified(USER))
        sizes = [len(call.kwargs["body"]["emails"]) for call in ask.await_args_list]
        self.assertEqual(sizes, [20, 5])

    async def test_a_cms_that_cannot_answer_fails_closed(self):
        for name, ask in (
            ("unreachable", AsyncMock(side_effect=TimeoutError())),
            ("error", _answer(500, {"error": "x"})),
            ("forbidden", _answer(403, {"error": "forbidden"})),
            # A failing status is never read as an answer, whatever its body.
            ("error with a body", _answer(503, {"verified": True})),
            ("not json", _answer(200, b"<html>")),
            ("wrong shape", _answer(200, {"verified": "yes"})),
        ):
            with self.subTest(name), patch(f"{MODULE}.cms_request", ask):
                with self.assertRaises(VerificationUnavailable):
                    await _educators([_threepid("t@x.org")]).is_verified(USER)

    async def test_a_server_without_the_cms_cannot_verify(self):
        educators = _educators([_threepid("t@x.org")], key="")
        with self.assertRaises(VerificationUnavailable):
            await educators.is_verified(USER)


class TestTheRetiredStandIn(unittest.TestCase):
    def test_an_old_config_naming_protected_courses_enabled_still_boots(self):
        # It stood in for the verified-educator check; deployed configs may
        # still set it, with any value, and it now changes nothing.
        from synapse_pangea_chat import PangeaChat

        base = {"cms_base_url": "http://cms.test", "cms_service_api_key": "k"}
        for value in (True, False, "yes"):
            parsed = PangeaChat.parse_config(
                {**base, "protected_courses_enabled": value}
            )
            self.assertFalse(hasattr(parsed, "protected_courses_enabled"), value)


if __name__ == "__main__":
    unittest.main()
