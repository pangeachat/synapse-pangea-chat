"""The app's read of a person's contact refusals: which body names one
refusal, and how the CMS's answers over an account's addresses are joined."""

import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from synapse_pangea_chat.config import PangeaChatConfig
from synapse_pangea_chat.notice_delivery.contact_preferences import (
    CONTACT_CATEGORIES,
    parse_clear,
)
from synapse_pangea_chat.notice_delivery.contact_refusal import (
    MAX_ADDRESSES_PER_ASK,
    ContactRefusals,
    ContactRefusalState,
    ContactRefusalUnavailable,
)

CMS_REQUEST = "synapse_pangea_chat.notice_delivery.contact_refusal.cms_request"


def _answer(refused=(), all_off=False, suppressed=False, disabled=False):
    return (
        200,
        json.dumps(
            {
                "refused_categories": list(refused),
                "all_off": all_off,
                "suppressed": suppressed,
                "disabled": disabled,
            }
        ).encode(),
    )


def _refusals(addresses):
    refusals = ContactRefusals(MagicMock(), PangeaChatConfig())
    refusals.confirmed_addresses = AsyncMock(return_value=addresses)  # type: ignore[method-assign]
    return refusals


class TestParseClear(unittest.TestCase):
    def test_a_kind_or_the_all_mail_switch(self):
        self.assertEqual(parse_clear({"category": "campaigns"}), ("campaigns", False))
        self.assertEqual(parse_clear({"all_off": True}), (None, True))

    def test_neither_both_or_the_wrong_type_names_nothing(self):
        for body in (
            None,
            [],
            {},
            {"category": "campaigns", "all_off": True},
            {"all_off": False},
            {"all_off": "true"},
            {"category": 3},
        ):
            self.assertIsNone(parse_clear(body), body)

    def test_only_a_kind_a_contact_can_refuse(self):
        self.assertNotIn("missed_message", CONTACT_CATEGORIES)
        self.assertNotIn("credential", CONTACT_CATEGORIES)
        self.assertIn("course_invite", CONTACT_CATEGORIES)
        for category in ("missed_message", "credential", "nonsense"):
            self.assertIsNone(parse_clear({"category": category}))


class TestContactRefusalState(unittest.IsolatedAsyncioTestCase):
    async def test_no_confirmed_address_asks_nothing_and_holds_nothing(self):
        refusals = _refusals([])
        with patch(CMS_REQUEST, new=AsyncMock()) as ask:
            self.assertEqual(await refusals.state("@a:x"), ContactRefusalState())
            self.assertEqual(
                await refusals.clear("@a:x", all_off=True), ContactRefusalState()
            )
        ask.assert_not_awaited()

    async def test_reads_the_state_for_the_accounts_addresses(self):
        refusals = _refusals(["a@x.org", "b@x.org"])
        with patch(
            CMS_REQUEST,
            new=AsyncMock(return_value=_answer(["campaigns"], suppressed=True)),
        ) as ask:
            state = await refusals.state("@a:x")
        self.assertEqual(
            state.to_json(),
            {
                "refused": ["campaigns"],
                "all_off": False,
                "suppressed": True,
                "disabled": False,
            },
        )
        assert ask.await_args is not None
        self.assertTrue(ask.await_args.args[2].endswith("/api/contacts/refusal/state"))
        self.assertEqual(
            ask.await_args.kwargs["body"], {"emails": ["a@x.org", "b@x.org"]}
        )

    async def test_more_addresses_than_one_ask_are_joined(self):
        addresses = [f"a{i}@x.org" for i in range(MAX_ADDRESSES_PER_ASK + 1)]
        refusals = _refusals(addresses)
        answers = [_answer(["campaigns"]), _answer(["suggestions"], all_off=True)]
        with patch(CMS_REQUEST, new=AsyncMock(side_effect=answers)) as ask:
            state = await refusals.state("@a:x")
        self.assertEqual(state.refused, {"campaigns", "suggestions"})
        self.assertTrue(state.all_off)
        self.assertEqual(ask.await_count, 2)
        self.assertEqual(ask.await_args_list[1].kwargs["body"]["emails"], ["a20@x.org"])

    async def test_clear_names_the_one_refusal(self):
        refusals = _refusals(["a@x.org"])
        with patch(CMS_REQUEST, new=AsyncMock(return_value=_answer())) as ask:
            await refusals.clear("@a:x", category="campaigns")
            await refusals.clear("@a:x", all_off=True)
        first, second = ask.await_args_list
        self.assertTrue(first.args[2].endswith("/api/contacts/refusal/clear"))
        self.assertEqual(
            first.kwargs["body"], {"emails": ["a@x.org"], "category": "campaigns"}
        )
        self.assertEqual(
            second.kwargs["body"], {"emails": ["a@x.org"], "all_off": True}
        )

    async def test_clear_refuses_both_or_neither(self):
        refusals = _refusals(["a@x.org"])
        for kwargs in ({}, {"category": "campaigns", "all_off": True}):
            with self.assertRaises(ValueError):
                await refusals.clear("@a:x", **kwargs)

    async def test_a_failing_or_misshapen_answer_raises(self):
        refusals = _refusals(["a@x.org"])
        bad = [
            (503, b""),
            (200, b"not json"),
            (200, b"[]"),
            (200, b'{"refused_categories": "campaigns"}'),
            (200, b'{"refused_categories": [], "all_off": "no"}'),
        ]
        for answer in bad:
            with patch(CMS_REQUEST, new=AsyncMock(return_value=answer)):
                with self.assertRaises(ContactRefusalUnavailable, msg=answer):
                    await refusals.state("@a:x")
        with patch(CMS_REQUEST, new=AsyncMock(side_effect=OSError("down"))):
            with self.assertRaises(ContactRefusalUnavailable):
                await refusals.state("@a:x")


if __name__ == "__main__":
    unittest.main()
