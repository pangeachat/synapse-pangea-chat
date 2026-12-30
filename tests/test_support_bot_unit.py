from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

from synapse_pangea_chat import PangeaChat
from synapse_pangea_chat.moderation.choreo_client import (
    ModerationCheckError,
    ModerationProxyUnsupportedError,
)
from synapse_pangea_chat.support_bot import support_bot as module
from synapse_pangea_chat.support_bot.choreo import SupportAnswer, _validated
from synapse_pangea_chat.support_bot.keys import ESCALATED_KEY, SUPPORT_BOT_KEY
from synapse_pangea_chat.support_bot.quiet import (
    _PAGE,
    QUIET_MS,
    Quiet,
    quiet_state,
)
from synapse_pangea_chat.support_bot.support_bot import SupportBot, message_text
from synapse_pangea_chat.support_bot.team_ping import Escalation, TeamNotReached

SUPPORT = "@support:test"
USER = "@ana:test"
ROOM = "!chat:test"
HOUR = 3_600_000
NOW = 1_800_000_000_000

BOT = {"body": "x", SUPPORT_BOT_KEY: True}
ESCALATED = {**BOT, ESCALATED_KEY: True}
PERSON = {"body": "Hi, this is Ana"}


class FakeStore:
    """Messages as (sender, hours before NOW, content), oldest first."""

    def __init__(self, messages: List[Any]) -> None:
        self._rows = [
            (f"${i}", sender, NOW - int(ago * HOUR), i)
            for i, (sender, ago, _) in enumerate(messages)
        ]
        self._contents = {f"${i}": m[2] for i, m in enumerate(messages)}
        self.db_pool = SimpleNamespace(runInteraction=self._run)

    async def _run(self, _desc: str, func: Any) -> Any:
        txn = MagicMock()

        def execute(_sql: str, args: Any) -> None:
            _room, before, limit = args
            rows = [r for r in reversed(self._rows) if r[3] < before]
            txn.fetchall.return_value = rows[:limit]

        txn.execute.side_effect = execute
        return func(txn)

    async def get_events(self, ids: List[str]) -> Dict[str, Any]:
        return {i: SimpleNamespace(content=self._contents[i]) for i in ids}


class TestQuietState(unittest.IsolatedAsyncioTestCase):
    async def _state(self, *messages: Any) -> Quiet:
        """The state for a message the user sends at NOW."""
        store = FakeStore([*messages, (USER, 0, {"body": "now"})])
        return await quiet_state(store, ROOM, SUPPORT, f"${len(messages)}", NOW)

    async def test_bot_answers_keep_it_talking(self) -> None:
        self.assertIs(await self._state(), Quiet.NO)
        self.assertIs(await self._state((USER, 1, {}), (SUPPORT, 1, BOT)), Quiet.NO)

    async def test_escalation_quiets_for_a_day_of_silence(self) -> None:
        self.assertIs(await self._state((SUPPORT, 23.9, ESCALATED)), Quiet.ESCALATED)
        self.assertEqual(QUIET_MS, 24 * HOUR)
        self.assertIs(await self._state((SUPPORT, 24, ESCALATED)), Quiet.NO)

    async def test_a_message_from_either_side_restarts_the_day(self) -> None:
        self.assertIs(
            await self._state(
                (SUPPORT, 60, ESCALATED), (USER, 40, {}), (SUPPORT, 20, PERSON)
            ),
            Quiet.ESCALATED,
        )

    async def test_silence_in_the_past_ended_it(self) -> None:
        self.assertIs(
            await self._state(
                (SUPPORT, 60, ESCALATED), (USER, 10, {}), (SUPPORT, 10, BOT)
            ),
            Quiet.NO,
        )

    async def test_a_person_without_an_escalation(self) -> None:
        self.assertIs(await self._state((SUPPORT, 5, PERSON)), Quiet.PERSON)
        self.assertIs(await self._state((SUPPORT, 25, PERSON)), Quiet.NO)
        # Deleted: nothing left to tell whose it was.
        self.assertIs(await self._state((SUPPORT, 5, {})), Quiet.NO)

    async def test_an_answer_that_arrived_meanwhile_counts(self) -> None:
        store = FakeStore([(USER, 0, {"body": "now"}), (SUPPORT, -0.01, PERSON)])
        self.assertIs(await quiet_state(store, ROOM, SUPPORT, "$0", NOW), Quiet.PERSON)

    async def test_reads_past_one_page(self) -> None:
        chatter: List[Any] = [(USER, 2, {})] * (_PAGE * 2)
        self.assertIs(
            await self._state((SUPPORT, 3, ESCALATED), *chatter), Quiet.ESCALATED
        )


def _event(**content: Any) -> Any:
    return SimpleNamespace(
        type="m.room.message",
        sender=USER,
        room_id=ROOM,
        event_id="$ask",
        origin_server_ts=NOW,
        content={"msgtype": "m.text", "body": "help me please", **content},
        is_state=lambda: False,
    )


class TestSupportBot(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.api = MagicMock()
        self.api.is_mine.return_value = True
        self.api.create_and_send_event_into_room = AsyncMock()
        self.api.update_room_membership = AsyncMock()
        self.api.account_data_manager.get_global = AsyncMock(return_value=None)
        self.quiet = self._patch("quiet_state", AsyncMock(return_value=Quiet.NO))
        self.ask = self._patch("ask_support", AsyncMock())
        self.ping = self._patch("ping_team", AsyncMock())
        self.sentry = self._patch("capture_message", MagicMock())
        self.proxy_guard = self._patch("assert_no_proxy_in_front_of", MagicMock())
        self.bot = self._bot()

    def _patch(self, name: str, double: Any) -> Any:
        patcher = patch.object(module, name, double)
        self.addCleanup(patcher.stop)
        patcher.start()
        return double

    def _bot(self) -> SupportBot:
        config = SimpleNamespace(
            support_bot_user_id=SUPPORT,
            support_bot_email="help@example.org",
            app_base_url="https://app.example.org/",
            moderation_choreo_base_url="https://choreo.test",
            moderation_choreo_access_token="token",
        )
        return SupportBot(self.api, config, AsyncMock())  # type: ignore[arg-type]

    def _posted(self) -> Optional[Dict[str, Any]]:
        calls = self.api.create_and_send_event_into_room.await_args_list
        self.assertLessEqual(len(calls), 1)
        return calls[0].args[0] if calls else None

    def _reasons(self) -> List[str]:
        return [c.kwargs["tags"]["reason"] for c in self.sentry.call_args_list]

    async def test_escalation_pings_without_message_text_then_quiets(self) -> None:
        self.ask.return_value = SupportAnswer(
            "I have told the team.", True, "Billing question"
        )
        await self.bot._answer(_event())
        self.ping.assert_awaited_once_with(
            Escalation(
                user_id=USER,
                reason="Billing question",
                chat_link=f"https://app.example.org/room/{ROOM}",
            )
        )
        posted = self._posted()
        assert posted is not None
        self.assertEqual(posted["sender"], SUPPORT)
        self.assertEqual(posted["content"]["body"], "I have told the team.")
        self.assertIs(posted["content"][ESCALATED_KEY], True)
        self.assertEqual(self._reasons(), [])

    async def test_failed_ping_is_captured_and_the_user_told(self) -> None:
        self.ask.return_value = SupportAnswer("I have told the team.", True, "Billing")
        for error in (TeamNotReached("no_ping_path"), RuntimeError("help me please")):
            self.api.create_and_send_event_into_room.reset_mock()
            self.sentry.reset_mock()
            self.ping.side_effect = error
            await self.bot._answer(_event())
            posted = self._posted()
            assert posted is not None
            self.assertIn("help@example.org", posted["content"]["body"])
            self.assertNotIn(ESCALATED_KEY, posted["content"])
            self.assertEqual(self._reasons(), ["team_not_reached"])
            self.assertNotIn("help me please", str(self.sentry.call_args_list))

    async def test_a_person_who_wrote_meanwhile_is_not_talked_over(self) -> None:
        self.ask.return_value = SupportAnswer("Late", True, "Billing")
        self.quiet.side_effect = [Quiet.NO, Quiet.PERSON]
        await self.bot._answer(_event())
        self.ping.assert_not_awaited()
        self.assertIsNone(self._posted())

    async def test_an_unexpected_failure_is_captured_without_the_text(self) -> None:
        self.quiet.side_effect = RuntimeError("help me please")
        await self.bot._answer_safely(_event(), True, True)
        self.assertEqual(self._reasons(), ["answer_failed"])
        tags = self.sentry.call_args.kwargs["tags"]
        self.assertEqual(tags["error_type"], "RuntimeError")
        self.assertNotIn("help me please", str(self.sentry.call_args_list))
        self.assertIsNone(self._posted())

    async def test_a_chat_that_is_not_direct_is_left_alone(self) -> None:
        await self.bot._answer_safely(_event(), False, False)
        self.ask.assert_not_awaited()

    async def test_only_the_background_process_listens(self) -> None:
        self.api.register_third_party_rules_callbacks.reset_mock()
        self.api.should_run_background_tasks.return_value = False
        self._bot()
        self.api.register_third_party_rules_callbacks.assert_not_called()

    async def test_refuses_to_start_behind_a_proxy(self) -> None:
        self.api.register_third_party_rules_callbacks.reset_mock()
        self.proxy_guard.side_effect = ModerationProxyUnsupportedError("proxied")
        with self.assertRaises(ModerationProxyUnsupportedError):
            self._bot()
        self.assertEqual(
            self.proxy_guard.call_args.args,
            (self.api.http_client.agent, "https://choreo.test"),
        )
        self.api.register_third_party_rules_callbacks.assert_not_called()

    def test_whose_messages_are_answered(self) -> None:
        self.assertTrue(self.bot._is_users_message(_event()))
        edit = _event(**{"m.relates_to": {"rel_type": "m.replace", "event_id": "$a"}})
        self.assertFalse(self.bot._is_users_message(edit))
        self.assertFalse(self.bot._is_users_message(_event(msgtype="m.notice")))
        for sender in (SUPPORT, "@bot:test"):
            event = _event()
            event.sender = sender
            self.assertFalse(self.bot._is_users_message(event), sender)


class TestMessageText(unittest.TestCase):
    def test_captions(self) -> None:
        cases: List[Tuple[Dict[str, Any], str]] = [
            ({"msgtype": "m.text", "body": " hi "}, "hi"),
            ({"msgtype": "m.image", "body": "a.png"}, ""),
            ({"msgtype": "m.image", "body": "a.png", "filename": "a.png"}, ""),
            ({"msgtype": "m.image", "body": "words", "filename": "a.png"}, "words"),
            ({"msgtype": "m.text", "body": 3}, ""),
        ]
        for content, text in cases:
            self.assertEqual(message_text(content), text, content)


class TestAnswerShape(unittest.TestCase):
    GOOD: Dict[str, Any] = {"reply": "Hi", "explained": True, "escalate": False}

    def test_good_answers(self) -> None:
        self.assertEqual(_validated(self.GOOD), SupportAnswer("Hi", False))
        answer = _validated(
            {**self.GOOD, "escalate": True, "escalation_reason": "two\nlines"}
        )
        self.assertEqual(answer.escalation_reason, "two lines")

    def test_anything_else_is_no_answer(self) -> None:
        for bad in (
            [],
            {},
            {**self.GOOD, "reply": " "},
            {**self.GOOD, "escalate": "yes"},
            {**self.GOOD, "escalate": True},
            {**self.GOOD, "screen": "settings"},
            {**self.GOOD, "screen": "s", "destination_path": "https://evil.test"},
            {**self.GOOD, "screen": "s", "destination_path": "//evil.test"},
        ):
            with self.assertRaises(ModerationCheckError, msg=str(bad)):
                _validated(bad)


class TestConfig(unittest.TestCase):
    BASE = {"cms_base_url": "https://cms.test", "cms_service_api_key": "k"}
    CHOREO = {"choreo_base_url": "https://choreo.test", "choreo_access_token": "t"}

    def test_off_unless_named(self) -> None:
        self.assertIsNone(PangeaChat.parse_config(self.BASE).support_bot_user_id)

    def test_on(self) -> None:
        config = PangeaChat.parse_config(
            {
                **self.BASE,
                "moderation": self.CHOREO,
                "support_bot": {"user_id": SUPPORT},
            }
        )
        self.assertEqual(config.support_bot_user_id, SUPPORT)
        self.assertEqual(config.support_bot_email, "support@pangea.chat")

    def test_half_configured_is_refused_at_startup(self) -> None:
        for block, moderation in (
            ({"user_id": SUPPORT}, {}),
            ({"user_id": "support"}, self.CHOREO),
            ({"email": "a@b.c"}, self.CHOREO),
            ({"user_id": SUPPORT, "email": "nobody"}, self.CHOREO),
            ({"user_id": SUPPORT, "emial": "a@b.c"}, self.CHOREO),
            ("support", self.CHOREO),
        ):
            with self.assertRaisesRegex(ValueError, "support_bot", msg=str(block)):
                PangeaChat.parse_config(
                    {**self.BASE, "moderation": moderation, "support_bot": block}
                )
