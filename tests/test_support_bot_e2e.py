"""E2E: a user's direct chat with Support is answered by the bot on a real
homeserver, and stays quiet when it must."""

from __future__ import annotations

import base64
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import psycopg2
import requests

from synapse_pangea_chat.support_bot.keys import (
    ACCOUNT_KEY,
    ANSWERS_KEY,
    DESTINATION_KEY,
    ESCALATED_KEY,
    LIMIT_KEY,
    REPORT_KEY,
    REQUEST_PERSON_KEY,
    SCREEN_KEY,
    STOPPED_KEY,
    SUGGESTED_KEY,
    SUPPORT_BOT_KEY,
    THANKED_KEY,
)
from synapse_pangea_chat.support_bot.pictures import (
    REPRESENTATION_TYPE,
    representation_content,
)
from synapse_pangea_chat.support_bot.redo import REDO_TYPE

from .base_e2e import BaseSynapseE2ETest
from .mock_support_server import ANSWER, MockSupportServer

SUPPORT = "@support:my.domain.name"
TEAM = "@team:my.domain.name"
EMAIL = "help@example.org"
#: More replies than any other test here gets in one chat.
LIMIT = 5
#: The message after two that are read over the limit.
LAST_READ = LIMIT + 3


class TestSupportBotE2E(BaseSynapseE2ETest):
    choreo: MockSupportServer
    support_token: Optional[str] = None
    team_token: Optional[str] = None

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.choreo = MockSupportServer().start()
        cls.addClassCleanup(cls.choreo.stop)

    async def _ready(self) -> None:
        self.choreo.reset()
        await self.homeserver(
            module_config={
                "app_base_url": "https://app.example.org",
                "moderation": {
                    "choreo_base_url": self.choreo.base_url,
                    "choreo_access_token": "syt_mock_service_token",
                },
                "support_bot": {
                    "user_id": SUPPORT,
                    "team_user_id": TEAM,
                    "email": EMAIL,
                    "daily_reply_limit": LIMIT,
                    "daily_message_limit": LAST_READ,
                },
            },
        )
        cls = type(self)
        if cls.support_token is None:
            user_id, cls.support_token = await self._register_localpart(
                "support", "pw", False
            )
            self.assertEqual(user_id, SUPPORT)
            user_id, cls.team_token = await self._register_localpart(
                "team", "pw", False
            )
            self.assertEqual(user_id, TEAM)

    def _call(
        self, method: str, path: str, token: Optional[str], body: Any = None
    ) -> Any:
        response = requests.request(
            method,
            f"{self.server_url}/_matrix/client/v3{path}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def _chat(
        self, name: str = "learner", invite: Tuple[str, ...] = (SUPPORT,)
    ) -> Tuple[str, str, str]:
        """As the app opens it: an invitation, then the user's m.direct."""
        user_id, token = await self.new_user(name)
        room = self._call(
            "POST",
            "/createRoom",
            token,
            {
                "preset": "trusted_private_chat",
                "is_direct": True,
                "invite": list(invite),
            },
        )["room_id"]
        self._call(
            "PUT",
            f"/user/{quote(user_id)}/account_data/m.direct",
            token,
            {SUPPORT: [room]},
        )
        return user_id, token, room

    def _send(self, room: str, token: Optional[str], **content: Any) -> str:
        content.setdefault("msgtype", "m.text")
        return self._send_event(room, token, "m.room.message", content)

    def _send_event(
        self, room: str, token: Optional[str], event_type: str, content: Any
    ) -> str:
        self._txn = getattr(self, "_txn", 0) + 1
        return self._call(
            "PUT",
            f"/rooms/{quote(room)}/send/{event_type}/{self.tag}-{self._txn}",
            token,
            content,
        )["event_id"]

    def _events(self, room: str, token: str, event_type: str) -> List[Dict[str, Any]]:
        chunk = self._call(
            "GET", f"/rooms/{quote(room)}/messages?dir=b&limit=50", token
        )
        return [e for e in reversed(chunk["chunk"]) if e["type"] == event_type]

    def _send_picture(self, room: str, token: str, data: bytes) -> str:
        response = requests.post(
            f"{self.server_url}/_matrix/media/v3/upload?filename=a.png",
            data=data,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "image/png"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        url = response.json()["content_uri"]
        return self._send(room, token, msgtype="m.image", body="a.png", url=url)

    def _bot_posts(self, room: str, token: str) -> List[Dict[str, Any]]:
        chunk = self._call(
            "GET", f"/rooms/{quote(room)}/messages?dir=b&limit=50", token
        )
        return [
            event["content"]
            for event in reversed(chunk["chunk"])
            if event["sender"] == SUPPORT
            and event["content"].get(SUPPORT_BOT_KEY) is True
        ]

    def _wait(self, check: Any, what: str, seconds: float = 20.0) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.1)
        self.fail(
            f"timed out waiting for {what}\n" + "\n".join(self.server_log()[-30:])
        )

    def _wait_for_posts(
        self, room: str, token: str, count: int
    ) -> List[Dict[str, Any]]:
        self._wait(
            lambda: len(self._bot_posts(room, token)) >= count, f"{count} bot posts"
        )
        return self._bot_posts(room, token)

    def _age_messages(self, room: str, hours: int) -> None:
        connection = psycopg2.connect(self.database_url)
        try:
            with connection, connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE events SET origin_server_ts = origin_server_ts - %s"
                    " WHERE room_id = %s AND type = 'm.room.message'",
                    (hours * 3_600_000, room),
                )
        finally:
            connection.close()

    def _requests_for(self, room: str) -> List[Dict[str, Any]]:
        return [r for r in self.choreo.requests if r["room_id"] == room]

    async def test_first_message_is_answered_as_support(self) -> None:
        await self._ready()
        user_id, token, room = await self._chat()
        self._call(
            "PUT",
            f"/user/{quote(user_id)}/account_data/profile",
            token,
            {"user_settings": {"source_language": "es"}},
        )
        self.choreo.answer = {
            **ANSWER,
            "screen": "settings",
            "destination_path": "/?left=settings",
        }

        event_id = self._send(room, token, body="How do I change my language?")

        posts = self._wait_for_posts(room, token, 1)
        self.assertEqual(
            posts,
            [
                {
                    "msgtype": "m.text",
                    "body": ANSWER["reply"],
                    SUPPORT_BOT_KEY: True,
                    ANSWERS_KEY: event_id,
                    SCREEN_KEY: "settings",
                    DESTINATION_KEY: "/?left=settings",
                }
            ],
        )
        asked = self._requests_for(room)
        self.assertEqual(asked[0].pop("about_user")["base_language"], "es")
        self.assertEqual(asked[0].pop("next_step_facts")["unread"], ["educator_list"])
        self.assertEqual(asked[0].pop("suggested_steps"), [])
        self.assertEqual(
            asked,
            [
                {
                    "user_id": user_id,
                    "room_id": room,
                    "event_id": event_id,
                    "text": "How do I change my language?",
                    "request_person": False,
                    "l1": "es",
                }
            ],
        )
        # A person can find the chat among Support's direct chats.
        direct = self._call(
            "GET",
            f"/user/{quote(SUPPORT)}/account_data/m.direct",
            self.support_token,
        )
        self.assertIn(room, direct[user_id])

    async def test_report_is_passed_through(self) -> None:
        await self._ready()
        _, token, room = await self._chat()
        report = {"screen": "practice", "l1": "fr", "sentry_event_id": "abc"}

        self._send(
            room,
            token,
            msgtype="m.image",
            body="This button does nothing",
            filename="screen.png",
            url="mxc://my.domain.name/x",
            **{REPORT_KEY: report},
        )

        self._wait_for_posts(room, token, 1)
        request = self._requests_for(room)[0]
        self.assertEqual(request["report"], report)
        self.assertEqual(request["text"], "This button does nothing")
        self.assertEqual(request["l1"], "fr")

    async def test_a_picture_is_described_once_and_kept_in_the_chat(self) -> None:
        await self._ready()
        _, token, room = await self._chat()
        self.choreo.answer = {**ANSWER, "image_description": "A settings page."}

        picture = self._send_picture(room, token, b"not really a png")

        self._wait_for_posts(room, token, 1)
        request = self._requests_for(room)[0]
        self.assertEqual(base64.b64decode(request["image"]), b"not really a png")
        stored = self._events(room, token, REPRESENTATION_TYPE)
        self.assertEqual(
            [(e["sender"], e["content"]) for e in stored],
            [(SUPPORT, representation_content(picture, "A settings page."))],
        )

        # The user can write this type of event too, and it is not believed.
        self._send_event(
            room, token, REPRESENTATION_TYPE, representation_content(picture, "Lies")
        )
        self._send(room, token, body="What is that?")
        self._wait_for_posts(room, token, 2)
        self.assertEqual(
            self._requests_for(room)[1]["history"][0],
            {
                "role": "user",
                "text": "",
                "has_picture": True,
                "image_description": "A settings page.",
            },
        )

    async def test_a_reply_is_written_again_once(self) -> None:
        await self._ready()
        _, token, room = await self._chat()
        # Formatting is for the reader: the handler is given the plain words.
        self.choreo.answer = {**ANSWER, "reply_html": "<h1><b>Open</b> Settings</h1>"}
        asked = self._send(room, token, body="How do I change it?")
        self._wait_for_posts(room, token, 1)
        posted = self._events(room, token, "m.room.message")[-1]
        reply = posted["event_id"]
        self.assertEqual(
            posted["content"],
            {
                "msgtype": "m.text",
                "body": ANSWER["reply"],
                "format": "org.matrix.custom.html",
                "formatted_body": "<b>Open</b> Settings",
                SUPPORT_BOT_KEY: True,
                ANSWERS_KEY: asked,
            },
        )
        self.choreo.answer = {
            **ANSWER,
            "reply": "The team was told.",
            "reply_html": "The <b>team</b> was told.",
            "escalate": True,
            "escalation_reason": "Asked for a person",
            "team_reached": True,
        }
        redo = {
            "m.relates_to": {"rel_type": REDO_TYPE, "event_id": reply},
            REDO_TYPE: {"reason": "Get me a person"},
        }

        self._send_event(room, token, REDO_TYPE, redo)

        edit = self._wait_for_posts(room, token, 2)[1]
        self.assertEqual(
            edit["m.relates_to"], {"rel_type": "m.replace", "event_id": reply}
        )
        new = edit["m.new_content"]
        self.assertIs(new[ESCALATED_KEY], True)
        self.assertEqual(
            (new["body"], new["formatted_body"]),
            ("The team was told.", "The <b>team</b> was told."),
        )
        request = self._requests_for(room)[1]
        self.assertEqual(
            (request["event_id"], request["text"]), (asked, "How do I change it?")
        )
        self.assertNotIn("history", request)
        self.assertEqual(
            request["redo"],
            {"rejected_reply": ANSWER["reply"], "reason": "Get me a person"},
        )

        # Replaced once already, and the new reply said a person is coming.
        # Messages are taken in order, so the next one arriving shows that this
        # one was left alone.
        self._send_event(room, token, REDO_TYPE, redo)
        self._send(room, token, body="Thanks")
        self._wait_for_posts(room, token, 3)
        later = self._requests_for(room)[2:]
        self.assertEqual([r["text"] for r in later], ["Thanks"])
        self.assertEqual(
            [m["text"] for m in later[0]["history"]],
            ["How do I change it?", "The team was told."],
        )

    async def test_a_slow_handler_does_not_slow_the_message(self) -> None:
        """Synapse answers the sender before it runs the hook, but the message
        reaches nobody's /sync until the hook returns, so both are timed."""
        await self._ready()
        _, token, room = await self._chat()
        self._send(room, token, body="hello")
        self._wait_for_posts(room, token, 1)
        self.choreo.delay_seconds = 3.0
        since = self._sync(token)["next_batch"]

        with ThreadPoolExecutor(max_workers=1) as pool:
            # Already waiting when the message is sent, as an open app is: a
            # request made afterwards would read the stored event at once.
            waiting = pool.submit(self._sync, token, since)
            time.sleep(0.5)
            start = time.monotonic()
            event_id = self._send(room, token, body="hello again")
            sent = time.monotonic() - start
            answer = waiting.result(timeout=15)
            delivered = time.monotonic() - start
        self.assertIn(event_id, self._sync_ids(answer, room))

        print(
            f"\nhandler held 3000 ms: sent in {sent * 1000:.0f} ms, "
            f"delivered in {delivered * 1000:.0f} ms"
        )
        self.assertLess(sent, 1.0)
        self.assertLess(delivered, 1.0)
        self._wait_for_posts(room, token, 2)

    def _sync(self, token: str, since: Optional[str] = None) -> Any:
        query = f"?timeout=10000&since={since}" if since else "?timeout=0"
        return self._call("GET", f"/sync{query}", token)

    @staticmethod
    def _sync_ids(answer: Any, room: str) -> List[str]:
        joined = answer.get("rooms", {}).get("join", {}).get(room, {})
        return [e["event_id"] for e in joined.get("timeline", {}).get("events", [])]

    async def test_failed_handler_is_reported_and_the_user_is_told(self) -> None:
        await self._ready()
        _, token, room = await self._chat()
        self.choreo.status = 503

        self._send(room, token, body="Is my subscription active?")

        posts = self._wait_for_posts(room, token, 1)
        self.assertIn(EMAIL, posts[0]["body"])
        self.assertNotIn(ANSWER["reply"], posts[0]["body"])
        self.assertTrue(posts[0]["body"].startswith("I'm an automated assistant."))
        self.assertIs(posts[0][ESCALATED_KEY], True)
        reply, invitation = self._call(
            "GET", f"/rooms/{quote(room)}/messages?dir=b&limit=2", token
        )["chunk"]
        self.assertEqual(reply["content"]["body"], posts[0]["body"])
        self.assertEqual(
            (invitation["sender"], invitation["state_key"]), (SUPPORT, TEAM)
        )
        log = "\n".join(self.server_log())
        self.assertEqual(len(self._requests_for(room)), 2)
        self.assertIn("support bot asks again", log)
        self.assertIn("support bot handler_failed", log)
        self.assertNotIn("Is my subscription active?", log)

        # It has said what it is, and the team is still invited.
        self._send(room, token, body="Hello?")
        posts = self._wait_for_posts(room, token, 2)
        self.assertTrue(posts[1]["body"].startswith("I can't answer right now."))
        members = self._events(room, token, "m.room.member")
        self.assertEqual([m["state_key"] for m in members].count(TEAM), 1)

    async def test_a_handler_that_was_briefly_away_is_asked_again(self) -> None:
        await self._ready()
        _, token, room = await self._chat()
        self.choreo.next_statuses = [503]

        self._send(room, token, body="how does this app work?")

        posts = self._wait_for_posts(room, token, 1)
        self.assertEqual([p["body"] for p in posts], [ANSWER["reply"]])
        first, second = self._requests_for(room)
        self.assertEqual(first, second)
        self.assertNotIn("support bot handler_failed", "\n".join(self.server_log()))

    async def test_many_chats_opened_at_once_are_all_answered(self) -> None:
        """More than Synapse lets one account join in a burst."""
        await self._ready()
        chats = [await self._chat(f"learner{n}") for n in range(12)]
        for _, token, room in chats:
            self._send(room, token, body="hello")
        for _, token, room in chats:
            self._wait_for_posts(room, token, 1)

    def _typing_watch(self, room: str, token: str) -> Callable[[], bool]:
        """Whether an app that is already open shows Support typing now."""
        since = self._sync(token)["next_batch"]
        typing = False

        def support_types() -> bool:
            nonlocal since, typing
            path = f"/sync?timeout=100&since={since}"
            answer = self._call("GET", path, token)
            since = answer["next_batch"]
            joined = answer.get("rooms", {}).get("join", {}).get(room, {})
            for event in joined.get("ephemeral", {}).get("events", []):
                if event["type"] == "m.typing":
                    typing = SUPPORT in event["content"]["user_ids"]
            return typing

        return support_types

    async def test_support_types_until_the_reply(self) -> None:
        await self._ready()
        _, token, room = await self._chat()
        support_types = self._typing_watch(room, token)
        self.choreo.delay_seconds = 3.0
        # The first message, which Support joins for, and one in an open chat.
        for count in (1, 2):
            self._send(room, token, body="hello")
            self._wait(support_types, "typing", 2.0)
            self.assertEqual(len(self._bot_posts(room, token)), count - 1)
            self._wait_for_posts(room, token, count)
            self._wait(lambda: not support_types(), "its end", 2.0)

        # Also through the wait before a second try, when both fail.
        self.choreo.delay_seconds = 0.0
        self.choreo.status = 503
        self._send(room, token, body="hello?")
        self._wait(lambda: len(self._requests_for(room)) == 3, "the first try")
        time.sleep(1)
        self.assertTrue(support_types())
        self._wait_for_posts(room, token, 3)
        self._wait(lambda: not support_types(), "its end", 2.0)
        self.assertNotIn("not shown in", "\n".join(self.server_log()))

    async def test_support_does_not_type_when_it_leaves_the_chat_to_a_person(
        self,
    ) -> None:
        await self._ready()
        _, token, room = await self._chat()
        self._send(room, token, body="Hello")
        self._wait_for_posts(room, token, 1)
        self._send(room, self.support_token, body="Hi, this is Ana")
        support_types = self._typing_watch(room, token)
        self.choreo.delay_seconds = 2.0

        self._send(room, token, body="Look", **{REPORT_KEY: {"screen": "practice"}})

        # The handler is being asked to save it, and nothing will be posted.
        self._wait(lambda: len(self._requests_for(room)) == 2, "the report")
        self.assertFalse(support_types())

    async def test_nobody_is_invited_when_the_team_was_not_reached(self) -> None:
        await self._ready()
        _, token, room = await self._chat()
        self.choreo.answer = {
            **ANSWER,
            "reply": "I could not reach the team.",
            "escalate": True,
            "escalation_reason": "Asked for a person",
            "team_reached": False,
        }

        self._send(room, token, body="A person", **{REQUEST_PERSON_KEY: True})
        posts = self._wait_for_posts(room, token, 1)

        self.assertTrue(self._requests_for(room)[0]["request_person"])
        self.assertEqual(posts[0]["body"], "I could not reach the team.")
        self.assertNotIn(ESCALATED_KEY, posts[0])
        members = self._events(room, token, "m.room.member")
        self.assertNotIn(TEAM, [m["state_key"] for m in members])
        self.choreo.reset()
        self._send(room, token, body="And another thing")
        self.assertEqual(
            self._wait_for_posts(room, token, 2)[1]["body"], ANSWER["reply"]
        )
        self.assertEqual(
            self._requests_for(room)[-1]["history"],
            [
                {"role": "user", "text": "A person"},
                {"role": "support", "text": "I could not reach the team."},
            ],
        )

    async def test_the_team_is_invited_answers_and_leaves(self) -> None:
        await self._ready()
        _, token, room = await self._chat()
        self.choreo.answer = {
            **ANSWER,
            "reply": "I invited someone from the team.",
            "escalate": True,
            "team_reached": True,
            "asked_for_person": True,
        }
        self._send(room, token, body="Can I talk to a person?")
        self._wait_for_posts(room, token, 1)
        # As the user sees it: the invitation, then the reply.
        chunk = self._call(
            "GET", f"/rooms/{quote(room)}/messages?dir=b&limit=3", token
        )["chunk"]
        reply, invitation = chunk[0], chunk[1]
        self.assertEqual(reply["content"]["body"], "I invited someone from the team.")
        self.assertEqual(
            (
                invitation["sender"],
                invitation["state_key"],
                invitation["content"]["membership"],
            ),
            (SUPPORT, TEAM, "invite"),
        )

        # Nobody has come yet: the bot is still the one who answers.
        self.choreo.answer = dict(ANSWER)
        self._send(room, token, body="Meanwhile, a question")
        self._wait_for_posts(room, token, 2)
        told = [r.get("team_invited") for r in self._requests_for(room)]
        self.assertEqual(told, [None, True])
        self.assertEqual(
            self._requests_for(room)[-1]["history"][1],
            {
                "role": "support",
                "text": "I invited someone from the team.",
                "asked_for_person": True,
            },
        )

        self._call("POST", f"/rooms/{quote(room)}/join", self.team_token, {})
        self._send(room, self.team_token, body="Hi, this is Ana")
        asked = len(self._requests_for(room))
        self._send(room, token, body="Hi Ana")
        self.choreo.answer = {"reply": None, "escalate": False}
        self._send(room, token, body="Look", **{REPORT_KEY: {"screen": "practice"}})
        self._wait(lambda: len(self._requests_for(room)) > asked, "the report")
        self.assertEqual(len(self._requests_for(room)), asked + 1)
        self.assertIs(self._requests_for(room)[-1]["quiet"], True)

        self.choreo.answer = dict(ANSWER)
        self._call("POST", f"/rooms/{quote(room)}/leave", self.team_token, {})
        self._send(room, token, body="One more question")
        posts = self._wait_for_posts(room, token, 3)
        self.assertEqual(len(posts), 3)
        self.assertIn(
            {"role": "support", "text": "Hi, this is Ana"},
            self._requests_for(room)[-1]["history"],
        )

    async def test_it_keeps_answering_until_a_person_writes(self) -> None:
        await self._ready()
        _, token, room = await self._chat()
        told = {
            **ANSWER,
            "reply": "The team was told.",
            "escalate": True,
            "escalation_reason": "Asked for a person",
            "team_reached": True,
        }
        self.choreo.answer = told
        self._send(room, token, body="A person", **{REQUEST_PERSON_KEY: True})
        posts = self._wait_for_posts(room, token, 1)
        self.assertEqual(posts[0]["body"], "The team was told.")
        self.assertIs(posts[0][ESCALATED_KEY], True)

        self.choreo.answer = dict(ANSWER)
        self._send(room, token, body="How do I change my language?")
        posts = self._wait_for_posts(room, token, 2)
        self.assertEqual(posts[1]["body"], ANSWER["reply"])
        self.assertNotIn(ESCALATED_KEY, posts[1])

        self._send(room, self.support_token, body="Hi, this is Ana")
        asked = len(self._requests_for(room))
        self._send(room, token, body="Hi Ana")
        # A report is still handed over to be kept, and not answered. The
        # handler has no reply to give for it.
        self.choreo.answer = {"reply": None, "escalate": False}
        self._send(room, token, body="Look", **{REPORT_KEY: {"screen": "practice"}})
        self._wait(lambda: len(self._requests_for(room)) > asked, "the report")
        self.assertEqual(len(self._requests_for(room)), asked + 1)
        self.assertIs(self._requests_for(room)[-1]["quiet"], True)

        # Asking for a person again still reaches the team.
        self.choreo.answer = told
        self._send(room, token, body="Hello?", **{REQUEST_PERSON_KEY: True})
        self._wait_for_posts(room, token, 3)

        self.choreo.answer = dict(ANSWER)
        self._age_messages(room, 25)
        self._send(room, token, body="A new question")
        posts = self._wait_for_posts(room, token, 4)
        self.assertEqual(len(posts), 4)
        self.assertEqual(self._requests_for(room)[-1]["text"], "A new question")
        self.assertNotIn("quiet", self._requests_for(room)[-1])
        self.assertNotIn("handler_failed", "\n".join(self.server_log()))

    async def test_what_the_bot_knows_about_the_user(self) -> None:
        await self._ready()
        user_id, token, room = await self._chat()

        def account_data(kind: str, content: Any) -> None:
            path = f"/user/{quote(user_id)}/account_data/{kind}"
            self._call("PUT", path, token, content)

        def create(**content: Any) -> str:
            return str(self._call("POST", "/createRoom", token, content)["room_id"])

        account_data(
            "profile",
            {
                "user_settings": {
                    "self_identified_role": "teacher",
                    "source_language": "en",
                    "target_language": "vi",
                    "user_cefr": "A1",
                },
                "instructions_settings": {"InstructionsEnum.welcomeTutorial": True},
            },
        )
        account_data(
            "pangea.journey_checklist", {"steps": {"complete_practice": 1700000000000}}
        )
        plan = {"type": "pangea.course_plan", "state_key": "", "content": {"uuid": "x"}}
        create(
            name="Vietnamese 1",
            creation_content={"type": "m.space"},
            initial_state=[plan],
        )
        saved = {"room_ids": ["!a:x", "!b:x"]}
        create(
            creation_content={"type": "p.analytics", "lang_code": "vi"},
            initial_state=[
                {
                    "type": "pangea.activity_room_ids",
                    "state_key": "",
                    "content": saved,
                }
            ],
        )

        self.choreo.answer = {
            **ANSWER,
            "suggested_step": "practice",
            "account_answer": True,
            "thanked": True,
        }
        self._send(room, token, body="What plan am I on?")
        post = self._wait_for_posts(room, token, 1)[0]
        self.assertEqual((post[SUGGESTED_KEY], post[ACCOUNT_KEY]), ("practice", True))
        asked = self._requests_for(room)[-1]
        self.assertNotIn("next_step_allowed", asked)
        self.assertNotIn("already_thanked", asked)
        self.assertEqual(
            asked["about_user"],
            {
                "says_role": "teacher",
                "base_language": "en",
                "target_language": "vi",
                "level_setting": "A1",
                "tips_closed": ["welcomeTutorial"],
                "first_time_steps": ["complete_practice"],
                "prompts": {},
                "courses": [{"name": "Vietnamese 1", "role": "admin"}],
                "saved_sessions": {"vi": 2},
                "level_reached": {},
                # No confirmed address, so nobody is asked.
                "verified_educator": False,
            },
        )

        self.choreo.answer = dict(ANSWER)
        self._send(room, token, body="Thanks")
        self._wait_for_posts(room, token, 2)
        asked = self._requests_for(room)[-1]
        self.assertIs(asked["next_step_allowed"], False)
        self.assertIs(asked["already_thanked"], True)
        marked = [m.get("account_answer") for m in asked["history"]]
        self.assertEqual(marked, [None, True])

        # Removed from the chat, the reply that said thanks counts no more.
        thanks = next(
            e["event_id"]
            for e in self._events(room, token, "m.room.message")
            if e["content"].get(THANKED_KEY)
        )
        path = f"/rooms/{quote(room)}/redact/{quote(thanks)}/{uuid.uuid4().hex}"
        self._call("PUT", path, token, {})
        self._send(room, token, body="One more thing")
        self._wait(lambda: len(self._requests_for(room)) == 3, "the next request")
        self.assertNotIn("already_thanked", self._requests_for(room)[-1])
        log = "\n".join(self.server_log())
        self.assertNotIn("about_user_unread", log)
        self.assertNotIn("thanks_unread", log)

    async def test_what_a_next_step_is_worked_out_from(self) -> None:
        await self._ready()
        user_id, token, room = await self._chat()
        teacher, teacher_token = await self.new_user("teacher")
        bot, bot_token = await self._register_localpart(
            f"bot-{uuid.uuid4().hex[:8]}", "pw", False
        )

        def event(kind: str, content: Any, key: str = "") -> Dict[str, Any]:
            return {"type": kind, "state_key": key, "content": content}

        def create(*state: Any, **content: Any) -> str:
            body = {**content, "initial_state": list(state)}
            reply = self._call("POST", "/createRoom", teacher_token, body)
            return str(reply["room_id"])

        def join(where: str, *tokens: str) -> None:
            for who in tokens:
                self._call("POST", f"/join/{quote(where)}", who, {})

        def put(where: str, kind: str, content: Any, key: str = "") -> None:
            path = f"/rooms/{quote(where)}/state/{kind}/{quote(key)}"
            self._call("PUT", path, teacher_token, content)

        link = {"via": [SUPPORT.split(":")[1]]}
        course = create(
            event("pangea.course_plan", {"uuid": "quest"}),
            name="Vietnamese 1",
            preset="public_chat",
            creation_content={"type": "m.space"},
        )

        def session(name: str, *, listed: bool = True) -> Tuple[str, Dict[str, Any]]:
            roles = {"roles": {"a": {"id": "a", "user_id": teacher}}}
            made = create(
                event("pangea.activity_plan", {"activity_id": name, "title": "long"}),
                event("pangea.activity_roles", roles),
                event("m.space.parent", link, course),
                preset="public_chat",
            )
            if listed:
                put(course, "m.space.child", link, made)
            return made, roles

        mine, roles = session("mine")
        other, _ = session("other")
        session("unlisted", listed=False)
        removed, _ = session("removed")
        put(course, "m.space.child", {}, removed)
        join(course, token)
        join(mine, token, bot_token)
        time.sleep(10)  # Synapse's own limit on how fast one person writes.
        left, _ = session("left")
        join(left, token)
        self._call("POST", f"/rooms/{quote(left)}/leave", token, {})
        self._send(mine, teacher_token, body="secret words")
        self._send(mine, token, body="secret words")

        pusher = {
            "kind": "http",
            "app_id": "com.talktolearn.chat.data_message",
            "app_display_name": "x",
            "device_display_name": "x",
            "pushkey": "secret key",
            "lang": "en",
            "data": {"url": "https://push.example.org/_matrix/push/v1/notify"},
        }
        self._call("POST", "/pushers/set", token, pusher)
        journey = {"steps": {"a": 1}, "prompts": {"get_the_app": {"dismissCount": 2}}}
        path = f"/user/{quote(user_id)}/account_data/pangea.journey_checklist"
        self._call("PUT", path, token, journey)

        self.choreo.answer = {**ANSWER, "suggested_step": "practice"}
        self._send(room, token, body="Hello")
        self._wait_for_posts(room, token, 1)
        asked = self._requests_for(room)[-1]
        self.assertEqual(asked["suggested_steps"], [])
        self.assertNotIn("secret", str(asked["next_step_facts"]))
        facts = asked["next_step_facts"]
        self.assertEqual(facts["unread"], ["educator_list"])
        self.assertEqual(facts["journey"], journey)
        self.assertEqual(
            facts["pushers"],
            [{"kind": "http", "app_id": "com.talktolearn.chat.data_message"}],
        )
        self.assertGreater(facts["account"]["creation_ts"], 1_700_000_000_000)
        rooms = {r["room_id"]: r for r in facts["rooms"]}
        self.assertEqual(set(rooms), {course, mine})
        self.assertEqual(rooms[course]["kind"], "course")
        self.assertEqual(rooms[course]["name"], "Vietnamese 1")
        self.assertEqual(rooms[course]["members"], sorted([teacher, user_id]))
        self.assertNotIn("messages", rooms[course])
        self.assertEqual(
            [e["type"] for e in rooms[course]["state"]],
            ["m.room.create", "m.room.power_levels", "pangea.course_plan"],
        )
        activity = rooms[mine]
        self.assertEqual(activity["kind"], "activity")
        self.assertEqual(activity["parent_course_room_id"], course)
        self.assertEqual(activity["members"], sorted([teacher, user_id, bot]))
        state = {e["type"]: e for e in activity["state"]}
        self.assertEqual(state["pangea.activity_roles"]["content"], roles)
        self.assertEqual(state["pangea.activity_roles"]["sender"], teacher)
        self.assertEqual(
            state["pangea.activity_plan"]["content"], {"activity_id": "mine"}
        )
        self.assertIsNone(activity["messages"]["bot"])
        self.assertGreaterEqual(
            activity["messages"]["mine"], activity["messages"]["person"]
        )
        sessions = {s["room_id"]: s for s in facts["course_sessions"]}
        self.assertEqual(set(sessions), {other, left})
        self.assertEqual(
            sessions[other],
            {
                "course_room_id": course,
                "room_id": other,
                "activity_id": "other",
                "members": [teacher],
                "roles": roles,
            },
        )

        # None for a day, and then the handler is told what it suggested.
        self._send(room, token, body="Thanks")
        self._wait_for_posts(room, token, 2)
        asked = self._requests_for(room)[-1]
        self.assertIs(asked["next_step_allowed"], False)
        self.assertNotIn("next_step_facts", asked)
        self._age_messages(room, 25)
        self._send(room, token, body="Hello again")
        self._wait_for_posts(room, token, 3)
        asked = self._requests_for(room)[-1]
        self.assertEqual(asked["suggested_steps"], ["practice"])
        self.assertIn("next_step_facts", asked)
        self.assertNotIn("next_step_unread", "\n".join(self.server_log()))

    async def test_the_daily_limit(self) -> None:
        await self._ready()
        _, token, room = await self._chat()
        for n in range(LIMIT):
            self._send(room, token, body=f"Question {n}")
            self._wait_for_posts(room, token, n + 1)

        # Read, and only the note comes back, once.
        nothing = {"reply": None, "escalate": False, "team_reached": None}
        self.choreo.answer = {**nothing, "limit_note": "Hết lượt hôm nay."}
        self._send(room, token, body="One more")
        note = self._wait_for_posts(room, token, LIMIT + 1)[-1]
        self.assertEqual(note["body"], "Hết lượt hôm nay.")
        self.assertIs(note[LIMIT_KEY], True)
        self._send(room, token, body="And another")
        self._wait(
            lambda: self._requests_for(room)[-1]["text"] == "And another", "the read"
        )
        over = self._requests_for(room)[LIMIT:]
        self.assertEqual([r["over_limit"] for r in over], [True, True])
        self.assertEqual([r["request_person"] for r in over], [False, False])
        self.assertNotIn("over_limit", self._requests_for(room)[LIMIT - 1])

        # The last message read: the team is told and invited, and the user told
        # that it was the last, after the advice when they are in danger.
        told = {"reply": "Call 911.", "escalate": True, "team_reached": True}
        self.choreo.answer = {**told, "stop_note": "Hết rồi."}
        self._send(room, token, body="The last one")
        advice, stop = self._wait_for_posts(room, token, LIMIT + 3)[-2:]
        self.assertEqual((advice["body"], stop["body"]), ("Call 911.", "Hết rồi."))
        self.assertNotIn(STOPPED_KEY, advice)
        self.assertEqual((stop[STOPPED_KEY], stop[ESCALATED_KEY]), (True, True))
        self.assertIs(self._requests_for(room)[-1]["last_read"], True)
        members = self._events(room, token, "m.room.member")
        self.assertIn(TEAM, [m["state_key"] for m in members])

        self._send(room, token, body="Nobody reads this")
        time.sleep(10)  # Synapse's own limit on how fast one person writes.
        self._send(room, token, body="A person", **{REQUEST_PERSON_KEY: True})
        time.sleep(3)
        self.assertEqual(len(self._bot_posts(room, token)), LIMIT + 3)
        self.assertEqual(len(self._requests_for(room)), LIMIT + 3)

        self.choreo.answer = dict(ANSWER)
        self._age_messages(room, 25)
        self._send(room, token, body="The next day")
        posts = self._wait_for_posts(room, token, LIMIT + 4)
        self.assertEqual(posts[-1]["body"], ANSWER["reply"])

    async def test_a_person_answering_as_support_is_left_to_it(self) -> None:
        await self._ready()
        _, token, room = await self._chat()
        self._send(room, token, body="Hello")
        self._wait_for_posts(room, token, 1)
        asked = len(self._requests_for(room))

        # Keys on a message from Support never trigger the bot.
        self._send(
            room,
            self.support_token,
            body="Hi, this is Ana",
            **{REQUEST_PERSON_KEY: True, REPORT_KEY: {"screen": "x"}},
        )
        self._send(room, token, body="Hi Ana")
        # The control still works: the team was never told. Messages are taken
        # in order, so this one arriving shows the one before was left alone.
        self._send(room, token, body="A person", **{REQUEST_PERSON_KEY: True})
        self._wait(lambda: len(self._requests_for(room)) > asked, "the request")
        self.assertEqual(
            [r["text"] for r in self._requests_for(room)[asked:]], ["A person"]
        )

    async def test_other_rooms_are_left_alone(self) -> None:
        await self._ready()
        friend, friend_token = await self.new_user("friend")
        _, token, group = await self._chat("host", invite=(SUPPORT, friend))
        _, other_token, chat = await self._chat("asker")

        self._send(group, token, body="Hello all")
        self._send(chat, other_token, msgtype="m.notice", body="automated")
        self._send(chat, other_token, body="A question")

        self._wait_for_posts(chat, other_token, 1)
        self.assertEqual(self._requests_for(group), [])
        self.assertEqual([r["text"] for r in self._requests_for(chat)], ["A question"])
