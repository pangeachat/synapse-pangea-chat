from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

from twisted.internet import defer, task
from twisted.internet.error import ConnectionRefusedError
from twisted.web.client import ResponseNeverReceived

from synapse_pangea_chat import PangeaChat
from synapse_pangea_chat.moderation.choreo_client import (
    ModerationCheckError,
    ModerationProxyUnsupportedError,
)
from synapse_pangea_chat.support_bot import support_bot as module
from synapse_pangea_chat.support_bot.choreo import (
    SupportAnswer,
    _validated,
    ask_support,
)
from synapse_pangea_chat.support_bot.history import message_text, recent_messages
from synapse_pangea_chat.support_bot.keys import (
    ANSWERS_KEY,
    ESCALATED_KEY,
    LIMIT_KEY,
    REPORT_KEY,
    REQUEST_PERSON_KEY,
    STOPPED_KEY,
    SUPPORT_BOT_KEY,
)
from synapse_pangea_chat.support_bot.limit import DailyLimit, Today, daily_limit
from synapse_pangea_chat.support_bot.pictures import (
    MAX_ENCODED_BYTES,
    REPRESENTATION_TYPE,
    PictureUnavailableError,
    encoded_picture,
    representation_content,
)
from synapse_pangea_chat.support_bot.quiet import (
    _PAGE,
    QUIET_MS,
    person_is_answering,
)
from synapse_pangea_chat.support_bot.redo import REDO_TYPE, redoable_reply
from synapse_pangea_chat.support_bot.support_bot import SupportBot
from synapse_pangea_chat.support_bot.typing_notice import TypingNotice

SUPPORT = "@support:test"
USER = "@ana:test"
TEAM = "@team:test"
ROOM = "!chat:test"
HOUR = 3_600_000
NOW = 1_800_000_000_000

BOT = {"body": "x", SUPPORT_BOT_KEY: True}
ESCALATED = {**BOT, ESCALATED_KEY: True}
PERSON = {"body": "Hi, this is Ana"}


class FakeStore:
    """Messages as (sender, hours before NOW, content), oldest first, and
    descriptions as (picture, content of the event that describes it)."""

    def __init__(self, messages: List[Any], described: Tuple[Any, ...] = ()) -> None:
        self._rows = [
            (f"${i}", sender, NOW - int(ago * HOUR), i)
            for i, (sender, ago, _) in enumerate(messages)
        ]
        self._contents = {f"${i}": m[2] for i, m in enumerate(messages)}
        self._described = [
            (picture, f"$d{i}") for i, (picture, _) in enumerate(described)
        ]
        self._contents.update({f"$d{i}": d[1] for i, d in enumerate(described)})
        self.db_pool = SimpleNamespace(runInteraction=self._run)

    async def _run(self, desc: str, func: Any) -> Any:
        txn = MagicMock()
        if desc == "pangea_support_bot_pictures":
            txn.fetchall.return_value = self._described
            return func(txn)

        def execute(_sql: str, args: Any) -> None:
            _room, before, limit = args
            rows = [r for r in reversed(self._rows) if r[3] < before]
            txn.fetchall.return_value = rows[:limit]

        txn.execute.side_effect = execute
        return func(txn)

    async def get_events(self, ids: List[str]) -> Dict[str, Any]:
        return {i: SimpleNamespace(content=self._contents[i]) for i in ids}


class TestDailyLimit(unittest.IsolatedAsyncioTestCase):
    LIMIT_NOTE = {**BOT, LIMIT_KEY: True}

    async def _today(self, *messages: Any, max_messages: int = 1000) -> Today:
        store = FakeStore(list(messages))
        return await daily_limit(store, ROOM, SUPPORT, USER, NOW, 3, max_messages)

    async def test_the_bots_replies_of_the_past_day_count(self) -> None:
        bot = (SUPPORT, 1, BOT)
        for messages, expected in (
            ((), DailyLimit.OPEN),
            ((bot, bot), DailyLimit.OPEN),
            ((bot, bot, bot), DailyLimit.READ_ONLY),
            # Only the bot's own, whatever a user puts on a message.
            ((bot, bot, (USER, 1, BOT), (SUPPORT, 1, PERSON)), DailyLimit.OPEN),
            # Written again, or removed since: each was a model call.
            ((bot, bot, (SUPPORT, 1, _edit("$0", "y"))), DailyLimit.READ_ONLY),
            ((bot, bot, (SUPPORT, 1, {})), DailyLimit.READ_ONLY),
            # It lifts as the replies get old, one at a time.
            (((SUPPORT, 24, BOT), bot, bot), DailyLimit.OPEN),
            (((SUPPORT, 23.9, BOT), bot, bot), DailyLimit.READ_ONLY),
        ):
            with self.subTest(messages=messages):
                self.assertIs((await self._today(*messages)).limit, expected)

    async def test_the_note_is_given_once_a_day_and_is_not_a_reply(self) -> None:
        bot = (SUPPORT, 1, BOT)
        note = (SUPPORT, 1, self.LIMIT_NOTE)
        old = (SUPPORT, 25, self.LIMIT_NOTE)
        for messages, expected in (
            ((bot, bot, note), Today(DailyLimit.OPEN, True)),
            ((bot, bot, bot, note), Today(DailyLimit.READ_ONLY, True)),
            ((old, bot, bot, bot), Today(DailyLimit.READ_ONLY, False)),
        ):
            with self.subTest(messages=messages):
                self.assertEqual(await self._today(*messages), expected)

    async def test_the_users_messages_count_up_to_this_one(self) -> None:
        replies = [(SUPPORT, 1, BOT)] * 3
        hm = (USER, 0.5, {"body": "hm"})
        for messages, expected in (
            ((hm, hm), DailyLimit.READ_ONLY),
            ((hm, hm, hm), DailyLimit.LAST_READ),
            ((hm, hm, hm, hm), DailyLimit.LAST_READ),
            # Removed, it was read all the same. An edit never was.
            ((hm, hm, (USER, 0.5, {})), DailyLimit.LAST_READ),
            ((hm, hm, (USER, 0.5, _edit("$0", "y"))), DailyLimit.READ_ONLY),
            # Yesterday's, a later one, and the team's.
            (((USER, 24, {"body": "hm"}), hm, hm), DailyLimit.READ_ONLY),
            ((hm, hm, (USER, -0.1, {"body": "hm"})), DailyLimit.READ_ONLY),
            ((hm, hm, (TEAM, 0.5, {"body": "hm"})), DailyLimit.READ_ONLY),
        ):
            with self.subTest(messages=messages):
                today = await self._today(*replies, *messages, max_messages=3)
                self.assertIs(today.limit, expected)
        # Below the reply limit the bot answers, however much the user writes.
        today = await self._today(*replies[:2], hm, hm, hm, max_messages=3)
        self.assertIs(today.limit, DailyLimit.OPEN)

    async def test_it_stops_reading_once_the_team_was_told(self) -> None:
        replies = [(SUPPORT, 1, BOT)] * 3
        hms = [(USER, 0.5, {"body": "hm"})] * 3
        stop = {**ESCALATED, STOPPED_KEY: True}
        for messages, expected in (
            ([(SUPPORT, 0.4, stop)], DailyLimit.STOPPED),
            # Told for another reason, before the limit: it is told again.
            ([(SUPPORT, 0.4, ESCALATED)], DailyLimit.LAST_READ),
            ([(USER, 0.4, stop)], DailyLimit.LAST_READ),
        ):
            with self.subTest(messages=messages):
                today = await self._today(*replies, *hms, *messages, max_messages=3)
                self.assertIs(today.limit, expected)
        today = await self._today((SUPPORT, 25, stop), *replies, *hms, max_messages=3)
        self.assertIs(today.limit, DailyLimit.LAST_READ)

    async def test_a_busy_chat_is_read_to_the_end_of_the_day(self) -> None:
        bot = (SUPPORT, 20, BOT)
        chatter = [(USER, 1, {"body": "hm"})] * (_PAGE + 5)
        today = await self._today(bot, bot, bot, *chatter)
        self.assertIs(today.limit, DailyLimit.READ_ONLY)


class TestPersonIsAnswering(unittest.IsolatedAsyncioTestCase):
    async def _quiet(self, *messages: Any) -> bool:
        """For a message the user sends at NOW."""
        store = FakeStore([*messages, (USER, 0, {"body": "now"})])
        asked = f"${len(messages)}"
        return await person_is_answering(store, ROOM, SUPPORT, asked, NOW)

    async def test_the_bot_keeps_talking_until_a_person_writes(self) -> None:
        self.assertFalse(await self._quiet())
        self.assertFalse(await self._quiet((USER, 1, {}), (SUPPORT, 1, BOT)))
        # The team was told, and nobody has written yet.
        told = (SUPPORT, 2, ESCALATED)
        self.assertFalse(await self._quiet(told, (USER, 1, {})))
        self.assertFalse(await self._quiet((SUPPORT, 2, _edit("$0", "y"))))
        self.assertTrue(await self._quiet(told, (SUPPORT, 1, PERSON)))

    async def test_a_person_quiets_it_for_a_day_of_silence(self) -> None:
        self.assertEqual(QUIET_MS, 24 * HOUR)
        self.assertTrue(await self._quiet((SUPPORT, 23.9, PERSON)))
        self.assertFalse(await self._quiet((SUPPORT, 24, PERSON)))
        # Deleted: nothing left to tell whose it was.
        self.assertFalse(await self._quiet((SUPPORT, 5, {})))

    async def test_a_message_from_either_side_restarts_the_day(self) -> None:
        person = (SUPPORT, 60, PERSON)
        self.assertTrue(
            await self._quiet(person, (USER, 40, {}), (SUPPORT, 20, PERSON))
        )
        self.assertTrue(await self._quiet(person, (USER, 40, {}), (USER, 20, {})))
        # A silence in the past ended it.
        self.assertFalse(await self._quiet(person, (USER, 10, {}), (SUPPORT, 9, BOT)))

    async def test_an_answer_that_arrived_meanwhile_counts(self) -> None:
        store = FakeStore([(USER, 0, {"body": "now"}), (SUPPORT, -0.01, PERSON)])
        self.assertTrue(await person_is_answering(store, ROOM, SUPPORT, "$0", NOW))

    async def test_reads_past_one_page(self) -> None:
        chatter: List[Any] = [(USER, 2, {})] * (_PAGE * 2)
        self.assertTrue(await self._quiet((SUPPORT, 3, PERSON), *chatter))


def _edit(target: str, body: str, **keys: Any) -> Dict[str, Any]:
    return {
        **BOT,
        **keys,
        "m.relates_to": {"rel_type": "m.replace", "event_id": target},
        "m.new_content": {**BOT, **keys, "body": body},
    }


class TestRedoableReply(unittest.IsolatedAsyncioTestCase):
    async def _allowed(self, *messages: Any, target: str = "$0") -> bool:
        reply = await redoable_reply(FakeStore(list(messages)), ROOM, SUPPORT, target)
        self.assertTrue(reply is None or reply.content.get("body") == "x")
        return reply is not None

    async def test_the_latest_reply_once(self) -> None:
        reply = (SUPPORT, 1, BOT)
        self.assertTrue(await self._allowed(reply))
        self.assertTrue(await self._allowed(reply, (USER, 1, {"body": "Hm"})))
        self.assertFalse(await self._allowed(reply, (SUPPORT, 0, BOT)))
        self.assertFalse(await self._allowed(reply, (SUPPORT, 0, _edit("$0", "y"))))

    async def test_never_an_escalation_a_person_or_the_user(self) -> None:
        told = (SUPPORT, 1, ESCALATED)
        self.assertFalse(await self._allowed(told))
        # What the bot says after it, while a person is awaited, can be.
        later = (SUPPORT, 0, BOT)
        self.assertTrue(await self._allowed(told, later, target="$1"))
        self.assertFalse(await self._allowed(told, later))
        self.assertFalse(await self._allowed((SUPPORT, 1, PERSON)))
        # The user cannot pass their own message off as the bot's.
        self.assertFalse(await self._allowed((USER, 1, BOT)))
        self.assertFalse(await self._allowed((SUPPORT, 1, {})))

    async def test_a_reply_further_back_than_a_page_is_found(self) -> None:
        chatter = [(USER, 1, {"body": "x"})] * (_PAGE + 5)
        self.assertTrue(await self._allowed((SUPPORT, 1, BOT), *chatter))


class TestPicture(unittest.IsolatedAsyncioTestCase):
    async def _reason(self, url: Any, media: Any = None) -> str:
        api = MagicMock(server_name="test")
        store = SimpleNamespace(get_local_media=AsyncMock(return_value=media))
        with self.assertRaises(PictureUnavailableError) as caught:
            await encoded_picture(api, store, url)
        return caught.exception.reason

    async def test_why_a_picture_is_left_out(self) -> None:
        def media(length: Optional[int], by: Optional[str] = None) -> Any:
            return SimpleNamespace(media_length=length, quarantined_by=by)

        self.assertEqual(await self._reason(None), "picture_bad_address")
        self.assertEqual(await self._reason("mxc://other/a"), "picture_not_local")
        self.assertEqual(await self._reason("mxc://test/a"), "picture_missing")
        for gone in (media(None), media(5, "@admin:test")):
            self.assertEqual(
                await self._reason("mxc://test/a", gone), "picture_missing"
            )
        # Base64 is a third longer than the file.
        largest = MAX_ENCODED_BYTES // 4 * 3
        self.assertEqual(
            await self._reason("mxc://test/a", media(largest + 1)), "picture_too_large"
        )


class TestHistory(unittest.IsolatedAsyncioTestCase):
    async def _history(self, *messages: Any, asked: int) -> List[Tuple[str, str]]:
        found = await recent_messages(
            FakeStore(list(messages)), ROOM, SUPPORT, USER, f"${asked}", NOW
        )
        self.assertTrue(all(set(m) == {"role", "text"} for m in found))
        return [(m["role"], m["text"]) for m in found]

    async def test_what_led_to_the_message_oldest_first(self) -> None:
        said = {"msgtype": "m.text", "body": "How?"}
        self.assertEqual(
            await self._history(
                (USER, 25, {"body": "yesterday"}),
                (USER, 3, {"body": "My report", REPORT_KEY: {"screen": "x"}}),
                (SUPPORT, 2, {**BOT, "body": "Open Settings."}),
                (USER, 0, said),
                (SUPPORT, 0, {"body": "afterwards"}),
                asked=3,
            ),
            [("user", "My report"), ("support", "Open Settings.")],
        )
        self.assertEqual(await self._history((USER, 0, said), asked=0), [])

    async def test_only_words_and_only_theirs(self) -> None:
        edit = {"body": "* x", "m.relates_to": {"rel_type": "m.replace"}}
        self.assertEqual(
            await self._history(
                (USER, 1, {"msgtype": "m.image", "body": "a.png"}),
                (USER, 1, {}),
                (USER, 1, edit),
                ("@other:test", 1, {"body": "someone else"}),
                (USER, 0, {"body": "now"}),
                asked=4,
            ),
            [],
        )

    async def test_a_picture_with_a_description_needs_no_words(self) -> None:
        picture = {"msgtype": "m.image", "body": "a.png"}
        captioned = {**picture, "body": "Look", "filename": "a.png"}
        described = ("$0", representation_content("$0", "A settings page."))
        # The latest of two is the one that counts.
        for_captioned = [
            ("$2", representation_content("$2", text)) for text in ("Old", "A map.")
        ]
        found = await recent_messages(
            FakeStore(
                [
                    (USER, 1, picture),
                    (USER, 1, picture),
                    (USER, 1, captioned),
                    (USER, 0, {"body": "now"}),
                ],
                (described, *for_captioned),
            ),
            ROOM,
            SUPPORT,
            USER,
            "$3",
            NOW,
        )
        self.assertEqual(
            found,
            [
                {"role": "user", "text": "", "image_description": "A settings page."},
                {"role": "user", "text": "Look", "image_description": "A map."},
            ],
        )

    async def test_a_replaced_reply_reads_as_it_does_now(self) -> None:
        self.assertEqual(
            await self._history(
                (SUPPORT, 2, {**BOT, "body": "old"}),
                (USER, 1, {"body": "typo"}),
                (USER, 1, _edit("$1", "fixed")),
                (USER, 0, {"body": "now"}),
                (SUPPORT, 0, _edit("$0", "new")),
                # The user cannot change what the bot said.
                (USER, 0, _edit("$0", "forged")),
                asked=3,
            ),
            [("support", "new"), ("user", "typo")],
        )

    async def test_the_team_speaks_as_support_and_strangers_are_left_out(self) -> None:
        store = FakeStore(
            [
                (TEAM, 1, {"body": "Ana here"}),
                ("@x:test", 1, {"body": "hm"}),
                (USER, 0, {"body": "now"}),
            ]
        )
        self.assertEqual(
            await recent_messages(store, ROOM, SUPPORT, USER, "$2", NOW, TEAM),
            [{"role": "support", "text": "Ana here"}],
        )

    async def test_wordless_messages_do_not_hide_the_words_before_them(self) -> None:
        said = (USER, 1, {"body": "words"})
        wordless = [(USER, 1, {"msgtype": "m.image", "body": "a.png"})] * (_PAGE + 5)
        after = [(USER, 0, {"body": "later"})] * (_PAGE + 5)
        found = await self._history(
            said, *wordless, (USER, 0, {"body": "now"}), *after, asked=len(wordless) + 1
        )
        self.assertEqual(found, [("user", "words")])

    async def test_at_most_twenty_and_the_latest(self) -> None:
        chatter: List[Any] = [(USER, 1, {"body": str(n)}) for n in range(23)]
        found = await self._history(*chatter, asked=22)
        self.assertEqual([text for _, text in found], [str(n) for n in range(2, 22)])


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
    team: Optional[str] = None

    def setUp(self) -> None:
        self.api = MagicMock()
        self.api.is_mine.return_value = True
        self.api.get_room_state = AsyncMock(return_value={})
        self.api.create_and_send_event_into_room = AsyncMock()
        self.join = self._patch("set_membership", AsyncMock())
        self.api.account_data_manager.get_global = AsyncMock(return_value=None)
        self.quiet = self._patch("person_is_answering", AsyncMock(return_value=False))
        self.limit = self._patch(
            "daily_limit", AsyncMock(return_value=Today(DailyLimit.OPEN))
        )
        self.history = self._patch("recent_messages", AsyncMock(return_value=[]))
        self.ask = self._patch("ask_support", AsyncMock())
        self.described = self._patch("stored_descriptions", AsyncMock(return_value={}))
        self.picture = self._patch("encoded_picture", AsyncMock(return_value="cGlj"))
        self.redoable = self._patch("redoable_reply", AsyncMock(return_value=None))
        self.sentry = self._patch("capture_message", MagicMock())
        self.proxy_guard = self._patch("assert_no_proxy_in_front_of", MagicMock())
        self.sleep = self.api._hs.get_clock.return_value.sleep = AsyncMock()
        self.bot = self._bot()

    def _patch(self, name: str, double: Any) -> Any:
        patcher = patch.object(module, name, double)
        self.addCleanup(patcher.stop)
        patcher.start()
        return double

    def _bot(self) -> SupportBot:
        config = SimpleNamespace(
            support_bot_user_id=SUPPORT,
            support_bot_team_user_id=self.team,
            support_bot_email="help@example.org",
            support_bot_daily_reply_limit=40,
            support_bot_daily_message_limit=80,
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

    async def test_only_an_escalation_that_reached_the_team_is_marked(self) -> None:
        for answer, marked in (
            (SupportAnswer("The team was told.", True, True), True),
            (SupportAnswer("The team was not reached.", True, False), False),
            (SupportAnswer("Open Settings.", False), False),
        ):
            self.api.create_and_send_event_into_room.reset_mock()
            self.ask.return_value = answer
            await self.bot._answer(_event())
            posted = self._posted()
            assert posted is not None
            self.assertEqual(posted["sender"], SUPPORT)
            self.assertEqual(posted["content"]["body"], answer.reply)
            self.assertEqual(ESCALATED_KEY in posted["content"], marked)
        self.assertEqual(self._reasons(), [])

    async def test_a_person_who_wrote_meanwhile_is_not_talked_over(self) -> None:
        for answer in (
            SupportAnswer("Late", False),
            SupportAnswer("Late", True, False),
            None,
        ):
            self.ask.return_value = answer
            self.ask.side_effect = None if answer else ModerationCheckError("down")
            self.quiet.side_effect = [False, True]
            await self.bot._answer(_event())
            self.assertIsNone(self._posted())

    async def test_an_unreachable_handler_is_asked_once_more(self) -> None:
        away = ModerationCheckError("refused", retryable=True)
        self.ask.side_effect = [away, SupportAnswer("Hi", False)]
        await self.bot._answer(_event())
        posted = self._posted()
        assert posted is not None
        self.assertEqual(posted["content"]["body"], "Hi")
        self.assertEqual(self._reasons(), [])
        self.sleep.assert_awaited_once()

        for errors, asked in (
            ([away, away], 2),
            ([away, ModerationCheckError("shape")], 2),
            ([ModerationCheckError("timeout")], 1),
        ):
            self.api.create_and_send_event_into_room.reset_mock()
            self.sentry.reset_mock()
            self.ask.reset_mock()
            self.ask.side_effect = errors
            await self.bot._answer(_event())
            posted = self._posted()
            assert posted is not None
            self.assertIn("help@example.org", posted["content"]["body"])
            self.assertEqual(self._reasons(), ["handler_failed"])
            self.assertEqual(self.ask.await_count, asked)

    async def test_a_person_who_took_over_during_the_wait_stops_the_retry(
        self,
    ) -> None:
        away = ModerationCheckError("refused", retryable=True)
        self.ask.side_effect = [away]
        self.quiet.side_effect = [False, True, True]
        await self.bot._answer(_event())
        self.ask.assert_awaited_once()

        # Their report is still saved.
        self.ask.reset_mock()
        self.ask.side_effect = [away, SupportAnswer("", False)]
        self.quiet.side_effect = [False, True, True]
        await self.bot._answer(_event(**{REPORT_KEY: {"screen": "practice"}}))
        self.assertIs(self.ask.await_args.args[0]["quiet"], True)

        self.ask.reset_mock()
        self.ask.side_effect = [away]
        self.quiet.side_effect = [False, True]
        await self.bot._redo(self._redo_request())
        self.ask.assert_awaited_once()

        self.assertIsNone(self._posted())
        self.assertEqual(self._reasons(), [])

    async def test_a_user_who_asks_for_a_person_is_retried_past_a_person(self) -> None:
        self.quiet.return_value = True
        self.ask.side_effect = [
            ModerationCheckError("refused", retryable=True),
            SupportAnswer("The team was told.", True, True),
        ]
        await self.bot._answer(_event(**{REQUEST_PERSON_KEY: True}))
        self.assertNotIn("quiet", self.ask.await_args.args[0])
        self.assertIsNotNone(self._posted())

    async def test_history_is_sent_only_when_there_is_some(self) -> None:
        self.ask.return_value = SupportAnswer("Hi", False)
        await self.bot._answer(_event())
        self.assertNotIn("history", self.ask.await_args.args[0])
        self.history.return_value = [{"role": "user", "text": "Hello"}]
        await self.bot._answer(_event())
        self.assertEqual(
            self.ask.await_args.args[0]["history"], self.history.return_value
        )

    async def test_a_report_during_quiet_is_only_saved(self) -> None:
        self.ask.return_value = SupportAnswer("", False)
        self.quiet.return_value = True
        await self.bot._answer(_event(**{REPORT_KEY: {"screen": "practice"}}))
        self.assertIs(self.ask.await_args.args[0]["quiet"], True)
        await self.bot._answer(_event())
        self.ask.assert_awaited_once()
        self.assertIsNone(self._posted())

    def _sent(self) -> List[Tuple[str, Dict[str, Any]]]:
        calls = self.api.create_and_send_event_into_room.await_args_list
        return [(c.args[0]["type"], c.args[0]["content"]) for c in calls]

    async def test_a_picture_is_sent_once_and_its_description_kept(self) -> None:
        picture = _event(msgtype="m.image", body="a.png", url="mxc://test/a")
        self.ask.return_value = SupportAnswer("Hi", False, image_description="A map.")
        await self.bot._answer(picture)
        self.assertEqual(self.ask.await_args.args[0]["image"], "cGlj")
        self.assertEqual(
            self._sent()[0],
            (REPRESENTATION_TYPE, representation_content("$ask", "A map.")),
        )
        self.assertEqual(self._sent()[1][1]["body"], "Hi")

        self.described.return_value = {"$ask": "A map."}
        await self.bot._answer(picture)
        asked = self.ask.await_args.args[0]
        self.assertEqual(asked["image_description"], "A map.")
        self.assertNotIn("image", asked)
        self.assertEqual(len(self._sent()), 3)

    async def test_a_picture_in_a_quiet_report_is_described_too(self) -> None:
        self.quiet.return_value = True
        self.ask.return_value = SupportAnswer("", False, image_description="A map.")
        report = {REPORT_KEY: {"screen": "practice"}}
        await self.bot._answer(_event(msgtype="m.image", url="mxc://test/a", **report))
        self.assertEqual(self.ask.await_args.args[0]["image"], "cGlj")
        self.assertEqual([kind for kind, _ in self._sent()], [REPRESENTATION_TYPE])

    async def test_the_reply_survives_a_picture_that_cannot_be_used(self) -> None:
        picture = _event(msgtype="m.image", body="a.png", url="mxc://test/a")
        self.ask.return_value = SupportAnswer("Hi", False, image_description="A map.")
        self.api.create_and_send_event_into_room.side_effect = [RuntimeError(), None]
        await self.bot._answer(picture)
        self.assertEqual(self._sent()[1][1]["body"], "Hi")

        self.api.create_and_send_event_into_room.side_effect = None
        self.picture.side_effect = PictureUnavailableError("picture_too_large")
        self.ask.return_value = SupportAnswer("Hi again", False)
        await self.bot._answer(picture)
        self.assertNotIn("image", self.ask.await_args.args[0])
        self.assertEqual(self._sent()[2][1]["body"], "Hi again")
        self.assertEqual(
            self._reasons(), ["description_not_stored", "picture_too_large"]
        )

    def _redo_request(self) -> Any:
        rejected = SimpleNamespace(
            event_id="$reply", content={**BOT, "body": "Wrong", ANSWERS_KEY: "$ask"}
        )
        self.redoable.return_value = rejected
        self.store = self.api._hs.get_datastores.return_value.main
        self.store.get_event = AsyncMock(return_value=_event())
        request = _event()
        request.type = REDO_TYPE
        request.event_id = "$redo"
        request.content = {
            "m.relates_to": {"rel_type": REDO_TYPE, "event_id": "$reply"},
            REDO_TYPE: {"reason": "Not what I asked"},
        }
        self.assertTrue(self.bot._is_users_message(request))
        return request

    async def test_a_redo_replaces_the_reply(self) -> None:
        request = self._redo_request()
        self.ask.return_value = SupportAnswer("The team was told.", True, True)
        self.quiet.side_effect = [False, True]
        await self.bot._redo(request)
        asked = self.ask.await_args.args[0]
        self.assertEqual((asked["event_id"], asked["text"]), ("$ask", "help me please"))
        self.assertEqual(
            asked["redo"], {"rejected_reply": "Wrong", "reason": "Not what I asked"}
        )
        posted = self._posted()
        assert posted is not None
        content = posted["content"]
        self.assertEqual(
            content["m.relates_to"], {"rel_type": "m.replace", "event_id": "$reply"}
        )
        for level in (content, content["m.new_content"]):
            self.assertEqual(level["body"], "The team was told.")
            self.assertIs(level[SUPPORT_BOT_KEY], True)
            self.assertIs(level[ESCALATED_KEY], True)

    async def test_a_redo_that_fails_or_comes_late_changes_nothing(self) -> None:
        request = self._redo_request()
        self.ask.side_effect = ModerationCheckError("down")
        await self.bot._redo(request)
        self.assertEqual(self._reasons(), ["handler_failed"])
        self.ask.side_effect = None
        self.ask.return_value = SupportAnswer("Late", False)
        self.quiet.side_effect = [False, True]
        await self.bot._redo(request)
        self.assertIsNone(self._posted())

    async def test_a_redo_that_is_not_allowed_asks_nothing(self) -> None:
        request = self._redo_request()
        self.quiet.return_value = True
        await self.bot._redo(request)
        self.quiet.return_value = False
        # The user removed their question.
        self.store.get_event.return_value = SimpleNamespace(content={})
        await self.bot._redo(request)
        self.redoable.return_value = None
        await self.bot._redo(request)
        request.content = {}
        await self.bot._redo(request)
        self.ask.assert_not_awaited()

    async def test_a_ping_that_was_made_is_recorded_whoever_wrote_meanwhile(
        self,
    ) -> None:
        self.ask.return_value = SupportAnswer("The team was told.", True, True)
        self.quiet.side_effect = [False, True]
        await self.bot._answer(_event())
        posted = self._posted()
        assert posted is not None
        self.assertIs(posted["content"][ESCALATED_KEY], True)

    async def test_over_the_limit_a_message_is_read_and_the_note_given_once(
        self,
    ) -> None:
        for note, noted, expected in (
            ("Hết lượt hôm nay.", False, "Hết lượt hôm nay."),
            (None, False, module.limit_text("help@example.org")),
            ("Hết lượt hôm nay.", True, None),
        ):
            with self.subTest(note=note, noted=noted):
                self.api.create_and_send_event_into_room.reset_mock()
                self.limit.return_value = Today(DailyLimit.READ_ONLY, noted)
                self.ask.return_value = SupportAnswer(None, False, limit_note=note)
                await self.bot._answer(_event())
                asked = self.ask.await_args.args[0]
                self.assertIs(asked["over_limit"], True)
                self.assertIs(asked["request_person"], False)
                posted = self._posted()
                if expected is None:
                    self.assertIsNone(posted)
                    continue
                assert posted is not None
                self.assertEqual(
                    posted["content"],
                    {
                        "msgtype": "m.text",
                        "body": expected,
                        LIMIT_KEY: True,
                        SUPPORT_BOT_KEY: True,
                        ANSWERS_KEY: "$ask",
                    },
                )

    async def test_over_the_limit_what_the_user_must_know_is_posted(self) -> None:
        self.limit.return_value = Today(DailyLimit.READ_ONLY, True)
        self.ask.return_value = SupportAnswer("Call 911.", True, True, limit_note="n")
        await self.bot._answer(_event())
        posted = self._posted()
        assert posted is not None
        self.assertEqual(posted["content"]["body"], "Call 911.")
        self.assertIs(posted["content"][ESCALATED_KEY], True)
        self.assertNotIn(LIMIT_KEY, posted["content"])
        self.assertNotIn(STOPPED_KEY, posted["content"])

    async def test_over_the_limit_a_failed_handler_is_as_ever(self) -> None:
        for limit in (DailyLimit.READ_ONLY, DailyLimit.LAST_READ):
            self.limit.return_value = Today(limit, True)
            self.api.create_and_send_event_into_room.reset_mock()
            self.ask.side_effect = ModerationCheckError("no", "timeout")
            await self.bot._answer(_event())
            posted = self._posted()
            assert posted is not None
            self.assertEqual(
                posted["content"]["body"], module.no_answer_text("help@example.org")
            )
            self.assertNotIn(LIMIT_KEY, posted["content"])
            self.assertNotIn(STOPPED_KEY, posted["content"])

    async def test_the_last_message_read_tells_the_team(self) -> None:
        self.limit.return_value = Today(DailyLimit.LAST_READ, True)
        for reached in (True, False):
            with self.subTest(reached=reached):
                self.api.create_and_send_event_into_room.reset_mock()
                self.ask.return_value = SupportAnswer("A person.", True, reached)
                await self.bot._answer(_event())
                asked = self.ask.await_args.args[0]
                self.assertIs(asked["request_person"], True)
                self.assertIs(asked["over_limit"], True)
                posted = self._posted()
                assert posted is not None
                self.assertEqual(posted["content"]["body"], "A person.")
                # Not told: the next message is read and tries again.
                self.assertEqual(STOPPED_KEY in posted["content"], reached)

    async def test_after_that_nothing_is_sent(self) -> None:
        self.limit.return_value = Today(DailyLimit.STOPPED, True)
        typing = self.bot._typing = MagicMock()
        for extra in ({}, {REQUEST_PERSON_KEY: True}, {REPORT_KEY: {"screen": "x"}}):
            await self.bot._answer_safely(_event(**extra), True, True)
        self.ask.assert_not_awaited()
        self.assertIsNone(self._posted())
        typing.show.assert_not_called()

    async def test_typing_over_the_limit_only_for_a_request_for_a_person(self) -> None:
        typing = self.bot._typing = MagicMock()
        for limit in (DailyLimit.READ_ONLY, DailyLimit.LAST_READ):
            self.limit.return_value = Today(limit)
            typing.show.reset_mock()
            await self.bot._show_typing(_event())
            typing.show.assert_not_called()
            await self.bot._show_typing(_event(**{REQUEST_PERSON_KEY: True}))
            typing.show.assert_called_once()

    async def test_a_report_saved_for_the_team_is_not_over_the_limit(self) -> None:
        self.limit.return_value = Today(DailyLimit.READ_ONLY)
        self.quiet.side_effect = [False, True, True]
        self.ask.side_effect = [
            ModerationCheckError("no", "transport", retryable=True),
            SupportAnswer(None, False),
        ]
        await self.bot._answer(_event(**{REPORT_KEY: {"screen": "x"}}))
        again = self.ask.await_args.args[0]
        self.assertIs(again["quiet"], True)
        self.assertNotIn("over_limit", again)

    async def test_nothing_is_written_again_over_the_limit(self) -> None:
        for limit in (DailyLimit.READ_ONLY, DailyLimit.LAST_READ, DailyLimit.STOPPED):
            self.limit.return_value = Today(limit)
            await self.bot._redo(self._redo_request())
        self.ask.assert_not_awaited()
        self.assertIsNone(self._posted())

    async def test_an_unexpected_failure_is_captured_without_the_text(self) -> None:
        self.quiet.side_effect = RuntimeError("help me please")
        await self.bot._answer_safely(_event(), True, True)
        self.assertEqual(self._reasons(), ["answer_failed"])
        tags = self.sentry.call_args.kwargs["tags"]
        self.assertEqual(tags["error_type"], "RuntimeError")
        self.assertNotIn("help me please", str(self.sentry.call_args_list))
        self.assertIsNone(self._posted())

    async def test_typing_shows_only_for_a_message_that_gets_a_reply(self) -> None:
        typing = self.bot._typing = MagicMock()
        self.ask.return_value = SupportAnswer("Hi", False)
        report = _event(**{REPORT_KEY: {"screen": "practice"}})
        asks_for_person = _event(**{REQUEST_PERSON_KEY: True})
        redo = self._redo_request()
        for event, quiet, redoable, shown in (
            (_event(), False, True, True),
            (_event(), True, True, False),
            (report, False, True, True),
            (report, True, True, False),
            (asks_for_person, True, True, True),
            (redo, False, True, True),
            (redo, True, True, False),
            (redo, False, False, False),
        ):
            for invited in (False, True):
                with self.subTest(event=event, quiet=quiet, invited=invited):
                    typing.reset_mock()
                    self.quiet.return_value = quiet
                    with patch.object(self.bot, "_is_direct", AsyncMock()):
                        with patch.object(
                            module,
                            "redoable_reply",
                            self.redoable if redoable else AsyncMock(return_value=None),
                        ):
                            await self.bot._answer_safely(event, invited, True)
                    self.assertEqual(typing.show.called, shown)
                    typing.clear.assert_called_with(ROOM, event.event_id)
        self.assertEqual(self._reasons(), [])

    async def test_typing_starts_after_the_join_and_outlasts_the_reply(self) -> None:
        typing = self.bot._typing = MagicMock()
        order: List[str] = []
        self.join.side_effect = lambda *a, **_: order.append("join")
        typing.show.side_effect = lambda *a: order.append("show")
        typing.clear.side_effect = lambda *a: order.append("clear")
        post = self.api.create_and_send_event_into_room
        post.side_effect = lambda *a: order.append("post")
        self.ask.return_value = SupportAnswer("Hi", False)
        await self.bot._answer_safely(_event(), True, True)
        self.assertEqual(order, ["join", "show", "post", "clear"])

        order.clear()
        post.side_effect = RuntimeError()
        await self.bot._answer_safely(_event(), True, True)
        self.assertEqual(order, ["join", "show", "clear"])

    async def test_typing_ends_when_a_person_takes_over_a_report(self) -> None:
        """What is left is saving the report, which may take a minute."""
        typing = self.bot._typing = MagicMock()
        cleared: List[bool] = []

        async def ask(*_: Any, **__: Any) -> SupportAnswer:
            cleared.append(typing.clear.called)
            if len(cleared) == 1:
                raise ModerationCheckError("refused", retryable=True)
            return SupportAnswer("", False)

        self.ask.side_effect = ask
        self.quiet.side_effect = [False, False, True, True]
        report = _event(**{REPORT_KEY: {"screen": "practice"}})
        await self.bot._answer_safely(report, True, True)
        self.assertEqual(cleared, [False, True])

    async def test_a_chat_that_is_not_direct_is_left_alone(self) -> None:
        await self.bot._answer_safely(_event(), False, False)
        self.ask.assert_not_awaited()

    async def test_only_the_background_process_listens(self) -> None:
        self.api.register_third_party_rules_callbacks.reset_mock()
        self.api.should_run_background_tasks.return_value = False
        self._bot()
        self.api.register_third_party_rules_callbacks.assert_not_called()

    async def test_an_event_announced_twice_is_answered_once(self) -> None:
        def member(membership: str) -> Any:
            return SimpleNamespace(membership=membership, content={})

        state = {
            ("m.room.create", ""): SimpleNamespace(content={}),
            ("m.room.member", USER): member("join"),
            ("m.room.member", SUPPORT): member("join"),
        }
        schedule = self.api._hs.get_clock.return_value.call_later
        await self.bot.on_new_event(_event(), state)  # type: ignore[arg-type]
        await self.bot.on_new_event(_event(), state)  # type: ignore[arg-type]
        schedule.assert_called_once()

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


class TestTypingNotice(unittest.TestCase):
    def setUp(self) -> None:
        self.reactor = task.Clock()
        self.sent: List[bool] = []
        #: What sending a notice does, for each one; then it just succeeds.
        self.outcomes: List[Any] = []
        api = MagicMock()
        hs = api._hs
        hs.hostname = "test"
        hs.get_clock.return_value.call_later = (
            lambda delay, f, *a, **_: self.reactor.callLater(delay.as_secs(), f, *a)
        )
        hs.get_federation_registry.return_value.on_edu = self._on_edu
        api.run_as_background_process = lambda _, func, *args: defer.ensureDeferred(
            func(*args)
        )
        self.typing = TypingNotice(api, SUPPORT)

    async def _on_edu(self, kind: str, origin: str, content: Dict[str, Any]) -> None:
        self.assertEqual((kind, origin), ("m.typing", "test"))
        self.assertEqual((content["room_id"], content["user_id"]), (ROOM, SUPPORT))
        self.sent.append(content["typing"])
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            await outcome

    def test_renewed_until_the_work_ends(self) -> None:
        self.typing.show(ROOM, "$a")
        self.assertEqual(self.sent, [True])
        self.reactor.pump([20.0] * 6)
        self.assertGreaterEqual(len(self.sent), 4)
        self.assertNotIn(False, self.sent)
        self.sent.clear()

        self.typing.clear(ROOM, "$a")
        self.typing.clear(ROOM, "$a")
        self.reactor.pump([60.0] * 3)
        self.assertEqual(self.sent, [False])
        self.assertEqual(self.typing._done, {})

    def test_an_older_message_does_not_clear_it_for_a_newer_one(self) -> None:
        self.typing.show(ROOM, "$a")
        self.typing.show(ROOM, "$b")
        self.typing.clear(ROOM, "$a")
        self.assertEqual(self.sent, [True])
        self.typing.clear(ROOM, "$b")
        self.assertEqual(self.sent, [True, False])

    def test_off_never_overtakes_the_next_on(self) -> None:
        slow: "defer.Deferred[None]" = defer.Deferred()
        self.outcomes = [None, slow]
        self.typing.show(ROOM, "$a")
        self.typing.clear(ROOM, "$a")
        self.typing.show(ROOM, "$b")
        self.assertEqual(self.sent, [True, False])
        slow.callback(None)
        self.assertEqual(self.sent, [True, False, True])
        self.typing.clear(ROOM, "$b")
        self.assertEqual(self.sent, [True, False, True, False])

    def test_a_notice_that_fails_or_hangs_stops_nothing(self) -> None:
        self.outcomes = [RuntimeError("secret"), defer.Deferred()]
        with self.assertLogs(
            "synapse.modules.synapse_pangea_chat.support_bot", "WARNING"
        ) as logs:
            self.typing.show(ROOM, "$a")
            self.reactor.pump([25.0, 10.0])
            self.typing.clear(ROOM, "$a")
        self.assertEqual(self.sent, [True, True, False])
        self.assertEqual(len(logs.output), 2)
        self.assertNotIn("secret", "".join(logs.output))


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


class TestRetryable(unittest.IsolatedAsyncioTestCase):
    """Which failures of a real exchange may be tried again."""

    async def _retryable(self, outcome: Any) -> bool:
        agent, clock = MagicMock(), MagicMock()
        clock.time.return_value = 0.0
        agent.request.return_value = (
            defer.fail(outcome)
            if isinstance(outcome, Exception)
            else defer.succeed(MagicMock(code=outcome))
        )
        with self.assertRaises(ModerationCheckError) as caught:
            await ask_support(
                {"text": "hi"}, "https://choreo.test", "t", agent=agent, clock=clock
            )
        return caught.exception.retryable

    async def test_only_when_unreachable_or_briefly_unavailable(self) -> None:
        for outcome, expected in (
            (ConnectionRefusedError(), True),
            (ResponseNeverReceived([]), True),
            (502, True),
            (503, True),
            (504, True),
            (500, False),
            (401, False),
            (422, False),
            (429, False),
            (RuntimeError(), False),
        ):
            with self.subTest(outcome=outcome):
                self.assertIs(await self._retryable(outcome), expected)


class TestTeamAccount(TestSupportBot):
    """Everything above holds with a team account too."""

    team = TEAM

    def _team_is(self, membership: str) -> None:
        member = SimpleNamespace(content={"membership": membership})
        key = ("m.room.member", TEAM)
        self.api.get_room_state.return_value = {key: member}

    async def test_an_escalation_invites_the_team_before_the_reply(self) -> None:
        order: List[str] = []
        self.join.side_effect = lambda *a, **_: order.append("invite")
        post = self.api.create_and_send_event_into_room
        post.side_effect = lambda *a: order.append("post")
        self.ask.return_value = SupportAnswer("I asked the team.", True, True)
        await self.bot._answer(_event())
        self.assertEqual(order, ["invite", "post"])
        args = self.join.await_args.args[1:]
        self.assertEqual(args, (SUPPORT, TEAM, ROOM, "invite"))
        self.assertIs(self.join.await_args.kwargs["ratelimit"], False)
        posted = self._posted()
        assert posted is not None
        self.assertIs(posted["content"][ESCALATED_KEY], True)

    async def test_nobody_is_invited_unless_the_reply_says_so(self) -> None:
        for answer in (
            SupportAnswer("Hi", False),
            SupportAnswer("I could not reach the team.", True, False),
        ):
            for limit in (DailyLimit.OPEN, DailyLimit.READ_ONLY):
                self.limit.return_value = Today(limit)
                self.ask.return_value = answer
                await self.bot._answer(_event())
        self.join.assert_not_awaited()

    async def test_an_invited_team_is_not_invited_again(self) -> None:
        self.ask.return_value = SupportAnswer("I asked the team.", True, True)
        self._team_is("invite")
        await self.bot._answer(_event())
        self.join.assert_not_awaited()
        self.assertIsNotNone(self._posted())

    async def test_a_team_that_left_is_invited_again(self) -> None:
        self.ask.return_value = SupportAnswer("I asked the team.", True, True)
        self._team_is("leave")
        await self.bot._answer(_event())
        self.join.assert_awaited_once()

    async def test_the_daily_limit_and_a_redo_invite_the_team(self) -> None:
        self.ask.return_value = SupportAnswer("I asked the team.", True, True)
        self.limit.return_value = Today(DailyLimit.LAST_READ)
        await self.bot._answer(_event())
        self.assertEqual(self.join.await_count, 1)
        self.limit.return_value = Today(DailyLimit.OPEN)
        await self.bot._redo(self._redo_request())
        self.assertEqual(self.join.await_count, 2)

    async def test_a_failed_invitation_is_reported_and_the_user_answered(self) -> None:
        self.join.side_effect = RuntimeError()
        self.ask.return_value = SupportAnswer("I invited someone.", True, True)
        await self.bot._answer(_event())
        self.assertEqual(self._reasons(), ["team_not_invited"])
        posted = self._posted()
        assert posted is not None
        self.assertEqual(posted["content"]["body"], "I invited someone.")
        self.assertIs(posted["content"][ESCALATED_KEY], True)

    async def test_the_bot_is_quiet_only_while_the_team_is_in_the_chat(self) -> None:
        typing = self.bot._typing = MagicMock()
        self.ask.return_value = SupportAnswer("Hi", False)
        for membership, answers in (("join", 0), ("invite", 1), ("leave", 1)):
            for content in ({}, {REQUEST_PERSON_KEY: True}):
                with self.subTest(membership=membership, content=content):
                    self.ask.reset_mock()
                    typing.reset_mock()
                    self.api.create_and_send_event_into_room.reset_mock()
                    self._team_is(membership)
                    await self.bot._answer_safely(_event(**content), True, True)
                    self.assertEqual(self.ask.await_count, answers)
                    self.assertEqual(typing.show.call_count, answers)

    async def test_a_report_to_the_team_in_the_chat_is_saved(self) -> None:
        self._team_is("join")
        self.ask.return_value = SupportAnswer("", False)
        await self.bot._answer(_event(**{REPORT_KEY: {"screen": "practice"}}))
        self.assertIs(self.ask.await_args.args[0]["quiet"], True)
        self.assertIsNone(self._posted())

    def test_who_may_be_in_a_support_chat(self) -> None:
        def chat(**members: str) -> bool:
            state: Any = {
                ("m.room.member", f"@{name}:test"): SimpleNamespace(
                    membership=membership
                )
                for name, membership in members.items()
            }
            state[("m.room.create", "")] = SimpleNamespace(content={})
            return self.bot._is_support_chat(USER, state)

        both = {"ana": "join", "support": "join"}
        self.assertTrue(chat(**both))
        for membership in ("invite", "join", "leave"):
            self.assertTrue(chat(**both, team=membership))
        self.assertFalse(chat(**both, friend="invite"))
        self.assertFalse(chat(**both, team="join", friend="join"))
        self.assertFalse(chat(ana="join", team="join"))

    def test_the_team_is_not_a_user(self) -> None:
        event = _event()
        self.assertTrue(self.bot._is_users_message(event))
        event.sender = TEAM
        self.assertFalse(self.bot._is_users_message(event))


class TestAnswerShape(unittest.TestCase):
    GOOD: Dict[str, Any] = {"reply": "Hi", "explained": True, "escalate": False}

    def test_good_answers(self) -> None:
        self.assertEqual(_validated(self.GOOD), SupportAnswer("Hi", False))
        for reached in (True, False):
            self.assertEqual(
                _validated({**self.GOOD, "escalate": True, "team_reached": reached}),
                SupportAnswer("Hi", True, reached),
            )

    #: Everything the handler's formatter can write.
    FROM_HANDLER = (
        "Open <strong>Settings</strong> &amp; tap:<ol><li>One<ul><li>a</li></ul>"
        '</li></ol>Then<br>this:<ol start="2"><li>Two</li></ol>Or write to '
        '<a href="mailto:support@pangea.chat">support@pangea.chat</a>.'
    )

    def test_formatting_is_optional_and_cut_down(self) -> None:
        for html, expected in (
            (None, None),
            ("", None),
            ("  ", None),
            ("<p><br></p>", None),
            ("<script></script>", None),
            (
                "<p><b>Open</b><br>this:</p><ul><li><strong>Chats</strong></li></ul>",
                "<p><b>Open</b><br>this:</p><ul><li><strong>Chats</strong></li></ul>",
            ),
            (self.FROM_HANDLER, self.FROM_HANDLER),
            ('<ol start="x" type="a"><li>a</li></ol>', "<ol><li>a</li></ol>"),
            ("1 < 2 & 3", "1 &lt; 2 &amp; 3"),
            ('<b onclick="x()" style="a">Hi</b><img src="x">', "<b>Hi</b>"),
            ("<h1>Hi</h1><mx-reply> you</mx-reply><!-- no -->", "Hi you"),
            (
                '<a href="https://a.test/?x=1&amp;y=2" target="_blank">a</a>',
                '<a href="https://a.test/?x=1&amp;y=2">a</a>',
            ),
            ('<a href="javascript:x()">a</a>', "<a>a</a>"),
            ('<a href="jav&#x09;ascript:x()">a</a>', "<a>a</a>"),
            ('<a href="http://a.test">a</a>', "<a>a</a>"),
            ('<a href="//a.test">a</a>', "<a>a</a>"),
            ('<a href="otherapp://open">a</a>', "<a>a</a>"),
            ("<b>open", "<b>open</b>"),
        ):
            with self.subTest(html=html):
                answer = _validated({**self.GOOD, "reply_html": html})
                self.assertEqual(answer.reply, "Hi")
                self.assertEqual(answer.reply_html, expected)

    def test_over_the_limit_there_may_be_no_reply(self) -> None:
        nothing = {"reply": None, "escalate": False, "limit_note": "Enough"}
        self.assertEqual(
            _validated(nothing, over_limit=True),
            SupportAnswer(None, False, limit_note="Enough"),
        )
        self.assertEqual(
            _validated({**nothing, "limit_note": None}, over_limit=True),
            SupportAnswer(None, False),
        )
        # Only then, and never when the team was asked.
        self.assertIsNone(_validated({**self.GOOD, "limit_note": "x"}).limit_note)
        with self.assertRaises(ModerationCheckError):
            _validated(nothing)
        told = {**nothing, "escalate": True, "team_reached": True}
        with self.assertRaises(ModerationCheckError):
            _validated(told, over_limit=True)

    def test_anything_else_is_no_answer(self) -> None:
        answers: List[Any] = [
            [],
            {},
            {**self.GOOD, "reply": " "},
            {**self.GOOD, "escalate": "yes"},
            {**self.GOOD, "escalate": True},
            {**self.GOOD, "escalate": True, "team_reached": "yes"},
            {**self.GOOD, "team_reached": True},
            {**self.GOOD, "reply_html": ["Hi"]},
            {**self.GOOD, "screen": "settings"},
            {**self.GOOD, "screen": "s", "destination_path": "https://evil.test"},
            {**self.GOOD, "screen": "s", "destination_path": "//evil.test"},
        ]
        for bad in answers:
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
        self.assertEqual(config.support_bot_daily_reply_limit, 40)
        self.assertEqual(config.support_bot_daily_message_limit, 80)

    def test_team_account(self) -> None:
        def parse(team: Any) -> Any:
            support_bot = {"user_id": SUPPORT, "team_user_id": team}
            return PangeaChat.parse_config(
                {**self.BASE, "moderation": self.CHOREO, "support_bot": support_bot}
            )

        self.assertEqual(parse(TEAM).support_bot_team_user_id, TEAM)
        for bad in ("team", 5, SUPPORT):
            with self.subTest(team=bad), self.assertRaises(ValueError):
                parse(bad)

    def test_daily_limits(self) -> None:
        for name in ("daily_reply_limit", "daily_message_limit"):

            def parse(limit: Any) -> Any:
                support_bot = {"user_id": SUPPORT, name: limit}
                config = PangeaChat.parse_config(
                    {**self.BASE, "moderation": self.CHOREO, "support_bot": support_bot}
                )
                return getattr(config, f"support_bot_{name}")

            self.assertEqual(parse(5), 5)
            for bad in (0, -1, True, "40", 2.5, None):
                with self.subTest(name, limit=bad), self.assertRaises(ValueError):
                    parse(bad)

    def test_support_must_be_exempt_while_moderation_is_on(self) -> None:
        def parse(**moderation: Any) -> Any:
            return PangeaChat.parse_config(
                {
                    **self.BASE,
                    "moderation": {**self.CHOREO, **moderation},
                    "support_bot": {"user_id": SUPPORT},
                }
            )

        for tier in ({"tier1_enabled": True}, {"tier2_enabled": True}):
            with self.assertRaisesRegex(ValueError, "exempt_user_id_globs"):
                parse(**tier, exempt_user_id_globs=["@bot:test"])
            config = parse(**tier, exempt_user_id_globs=["@bot:test", SUPPORT])
            self.assertEqual(config.support_bot_user_id, SUPPORT)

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
