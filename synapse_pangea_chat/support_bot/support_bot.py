"""The support bot's place in the homeserver (pangeachat/.github#1197).

Every account can have a support chat: a direct chat with the Support account.
When its user writes there, this asks the choreographer's support handler and
posts the answer as Support. What the bot says, and when it escalates, is the
handler's; this owns noticing the message, the quiet rule, the ping and the
post.

The hook is ``on_new_event``: it runs after the message is stored, on every
process, and Synapse awaits it, so it decides from the event and the state it
is handed and leaves the rest to a background process. One process does the
work, or every worker would answer. An answer in progress when that process
stops is lost.
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional

from synapse.api.constants import AccountDataTypes, EventTypes, Membership
from synapse.events import EventBase
from synapse.module_api import ModuleApi
from synapse.types import StateMap
from synapse.util.async_helpers import Linearizer
from synapse.util.duration import Duration
from synapse.util.frozenutils import unfreeze

from synapse_pangea_chat.bot_user_ids import is_probable_bot_user_id
from synapse_pangea_chat.config import PangeaChatConfig
from synapse_pangea_chat.moderation.choreo_client import (
    ModerationCheckError,
    assert_no_proxy_in_front_of,
)
from synapse_pangea_chat.moderation.compat import reraise_if_cancelled
from synapse_pangea_chat.moderation.log_safety import error_site
from synapse_pangea_chat.sentry_capture import capture_message
from synapse_pangea_chat.support_bot.choreo import SupportAnswer, ask_support
from synapse_pangea_chat.support_bot.keys import (
    DESTINATION_KEY,
    ESCALATED_KEY,
    REPORT_KEY,
    REQUEST_PERSON_KEY,
    SCREEN_KEY,
    SUPPORT_BOT_KEY,
)
from synapse_pangea_chat.support_bot.quiet import Quiet, quiet_state
from synapse_pangea_chat.support_bot.team_ping import (
    Escalation,
    TeamNotReached,
    ping_team,
)

logger = logging.getLogger("synapse.modules.synapse_pangea_chat.support_bot")

#: Message types whose body is a caption only when it differs from the file's
#: name (Matrix media captions).
_MEDIA_TYPES = frozenset({"m.image", "m.video", "m.audio", "m.file"})
#: What a person sends. Leaves out ``m.notice``, which is for automated
#: messages, so two bots never answer each other.
_ANSWERED_TYPES = _MEDIA_TYPES | {"m.text", "m.emote"}

_PROFILE_ACCOUNT_DATA_TYPE = "profile"

#: ``ensure_direct_message``'s additive m.direct write: (user, other, room).
MarkDirect = Callable[[str, str, str], Awaitable[bool]]


def no_answer_text(support_email: str) -> str:
    return (
        "This is an automated message. I can't answer right now. "
        f"Please try again later, or email us at {support_email}."
    )


def team_not_reached_text(support_email: str) -> str:
    return (
        "This is an automated message. I could not reach the team. "
        f"Please email us at {support_email}."
    )


class SupportBot:
    def __init__(
        self, api: ModuleApi, config: PangeaChatConfig, mark_direct: MarkDirect
    ) -> None:
        assert config.support_bot_user_id is not None
        self._api = api
        self._support = config.support_bot_user_id
        self._email = config.support_bot_email
        self._app_base_url = config.app_base_url.rstrip("/")
        self._choreo_base_url = config.moderation_choreo_base_url or ""
        self._choreo_token = config.moderation_choreo_access_token or ""
        self._mark_direct = mark_direct
        self._store: Any = api._hs.get_datastores().main
        self._clock = api._hs.get_clock()
        # One message at a time in a chat, so a second one sees the escalation
        # the first one caused.
        self._chats = Linearizer("pangea_support_bot", clock=self._clock)
        # Support's m.direct is one read-modify-write list for every chat.
        self._direct = Linearizer("pangea_support_bot_direct", clock=self._clock)
        if api.should_run_background_tasks():
            # Raises. Tier 2 asks the same, but only when it is on.
            assert_no_proxy_in_front_of(
                api.http_client.agent,
                self._choreo_base_url,
                turn_off="remove the support_bot block",
            )
            api.register_third_party_rules_callbacks(on_new_event=self.on_new_event)

    async def on_new_event(self, event: EventBase, state: StateMap[EventBase]) -> None:
        """Awaited for every event on the homeserver, and the event reaches
        nobody's /sync until it returns: no I/O here."""
        try:
            if not self._is_users_message(event) or not self._is_two_person_chat(
                event.sender, state
            ):
                return
            support = state[(EventTypes.Member, self._support)]
            self._clock.call_later(
                Duration(milliseconds=0),
                self._api.run_as_background_process,
                "pangea_support_bot_answer",
                self._answer_safely,
                event,
                support.membership == Membership.INVITE,
                support.content.get("is_direct") is True,
            )
        except Exception as e:
            # A failure here must never delay the event itself.
            self._report("hook_failed", event, e)

    def _is_users_message(self, event: EventBase) -> bool:
        """A new message a person on this server wrote. Nothing the Support
        account sends gets further, whatever keys it carries."""
        if event.type != EventTypes.Message or event.is_state():
            return False
        sender = event.sender
        if (
            sender == self._support
            or not self._api.is_mine(sender)
            or is_probable_bot_user_id(sender)
        ):
            return False
        if event.content.get("msgtype") not in _ANSWERED_TYPES:
            return False
        relation = event.content.get("m.relates_to")
        # An edit is not a new question.
        return not (
            isinstance(relation, Mapping) and relation.get("rel_type") == "m.replace"
        )

    def _is_two_person_chat(self, sender: str, state: StateMap[EventBase]) -> bool:
        """Only the sender and Support are in the room or invited to it."""
        support = state.get((EventTypes.Member, self._support))
        if support is None or support.membership not in (
            Membership.JOIN,
            Membership.INVITE,
        ):
            return False
        create = state.get((EventTypes.Create, ""))
        if create is None or create.content.get("type"):
            return False
        present = {
            key
            for (event_type, key), member in state.items()
            if event_type == EventTypes.Member
            and member.membership in (Membership.JOIN, Membership.INVITE)
        }
        return present == {sender, self._support}

    async def _answer_safely(
        self, event: EventBase, invited: bool, invited_as_direct: bool
    ) -> None:
        try:
            if not (
                (invited and invited_as_direct)
                or await self._is_direct(event.sender, self._support, event.room_id)
                or await self._is_direct(self._support, event.sender, event.room_id)
            ):
                return
            async with self._chats.queue(event.room_id):
                if invited:
                    await self._join(event)
                await self._answer(event)
        except Exception as e:
            reraise_if_cancelled(e)
            self._report("answer_failed", event, e)

    async def _answer(self, event: EventBase) -> None:
        request = await self._request(event)
        if await self._leaves_it_to_a_person(event, request):
            # A report is kept whatever the bot does, and the handler keeps it.
            if "report" in request:
                await self._ask(event, request)
            return
        answer = await self._ask(event, request)
        # A person may have written while the handler was working.
        if await self._leaves_it_to_a_person(event, request):
            return
        if answer is None:
            await self._post(event, no_answer_text(self._email))
            return
        if not answer.escalate:
            await self._post(event, answer.reply, _button(answer))
            return
        if await self._reach_team(event, answer):
            await self._post(
                event, answer.reply, {**_button(answer), ESCALATED_KEY: True}
            )
        else:
            # Not the handler's reply, which says the team was told. And not
            # an escalation: nobody is coming, so the bot keeps answering.
            await self._post(event, team_not_reached_text(self._email))

    async def _leaves_it_to_a_person(
        self, event: EventBase, request: Mapping[str, Any]
    ) -> bool:
        quiet = await quiet_state(
            self._store,
            event.room_id,
            self._support,
            event.event_id,
            event.origin_server_ts,
        )
        if quiet is Quiet.PERSON:
            return not request["request_person"]
        return quiet is Quiet.ESCALATED

    async def _request(self, event: EventBase) -> Dict[str, Any]:
        content = event.content
        request: Dict[str, Any] = {
            "user_id": event.sender,
            "room_id": event.room_id,
            "event_id": event.event_id,
            "text": message_text(content),
            "request_person": content.get(REQUEST_PERSON_KEY) is True,
        }
        report = content.get(REPORT_KEY)
        if isinstance(report, Mapping):
            request["report"] = unfreeze(report)
        elif report is not None:
            self._report("malformed_report", event)
        l1 = report.get("l1") if isinstance(report, Mapping) else None
        if not isinstance(l1, str) or not l1:
            l1 = await self._base_language(event.sender)
        if l1:
            request["l1"] = l1
        return request

    async def _base_language(self, user_id: str) -> Optional[str]:
        profile: Any = await self._api.account_data_manager.get_global(
            user_id, _PROFILE_ACCOUNT_DATA_TYPE
        )
        settings = (
            profile.get("user_settings") if isinstance(profile, Mapping) else None
        )
        language = (
            settings.get("source_language") if isinstance(settings, Mapping) else None
        )
        return language if isinstance(language, str) else None

    async def _ask(
        self, event: EventBase, request: Mapping[str, Any]
    ) -> Optional[SupportAnswer]:
        """The handler's answer; None, reported, when it gave none."""
        try:
            return await ask_support(
                request,
                self._choreo_base_url,
                self._choreo_token,
                agent=self._api.http_client.agent,
                clock=self._clock,
            )
        except ModerationCheckError as e:
            self._report("handler_failed", event, e, kind=e.kind)
            return None

    async def _reach_team(self, event: EventBase, answer: SupportAnswer) -> bool:
        try:
            await ping_team(
                Escalation(
                    user_id=event.sender,
                    reason=answer.escalation_reason or "",
                    chat_link=f"{self._app_base_url}/room/{event.room_id}",
                )
            )
            return True
        except Exception as e:
            reraise_if_cancelled(e)
            cause = e.reason if isinstance(e, TeamNotReached) else "unexpected"
            self._report("team_not_reached", event, e, kind=cause)
            return False

    async def _join(self, event: EventBase) -> None:
        """Take the invitation the app sends when a user opens the chat;
        nobody else accepts it. Joining again is a no-op."""
        await self._api.update_room_membership(
            self._support, self._support, event.room_id, Membership.JOIN
        )
        try:
            # So the person who answers sees it as a direct chat.
            async with self._direct.queue("m.direct"):
                await self._mark_direct(self._support, event.sender, event.room_id)
        except Exception as e:
            reraise_if_cancelled(e)
            # The user still gets an answer.
            self._report("mark_direct_failed", event, e)

    async def _is_direct(self, user_id: str, other: str, room_id: str) -> bool:
        direct: Any = await self._api.account_data_manager.get_global(
            user_id, AccountDataTypes.DIRECT
        )
        rooms = direct.get(other) if isinstance(direct, Mapping) else None
        return isinstance(rooms, (list, tuple)) and room_id in rooms

    async def _post(
        self, event: EventBase, body: str, extra: Optional[Mapping[str, Any]] = None
    ) -> None:
        await self._api.create_and_send_event_into_room(
            {
                "type": EventTypes.Message,
                "room_id": event.room_id,
                "sender": self._support,
                "content": {
                    "msgtype": "m.text",
                    "body": body,
                    **(extra or {}),
                    SUPPORT_BOT_KEY: True,
                },
            }
        )

    def _report(
        self,
        reason: str,
        event: EventBase,
        error: Optional[BaseException] = None,
        *,
        kind: Optional[str] = None,
    ) -> None:
        """To the log and to Sentry, every time: each one is a user who asked
        us something. The error's type and place only, since its message or
        its frames could carry what they wrote."""
        tags: Dict[str, str] = {"reason": reason}
        if kind is not None:
            tags["kind"] = kind
        if error is not None:
            tags.update(error_type=type(error).__name__, error_site=error_site(error))
        logger.warning("support bot %s for %s: %s", reason, event.event_id, tags)
        capture_message(
            f"support bot: {reason}",
            level="error",
            tags=tags,
            without_breadcrumbs=True,
        )


def _button(answer: SupportAnswer) -> Dict[str, Any]:
    if answer.destination_path is None:
        return {}
    return {SCREEN_KEY: answer.screen, DESTINATION_KEY: answer.destination_path}


def message_text(content: Mapping[str, Any]) -> str:
    """The user's words: "" for a file, picture or voice message without any."""
    body = content.get("body")
    if not isinstance(body, str):
        return ""
    if content.get("msgtype") in _MEDIA_TYPES:
        filename = content.get("filename")
        if not isinstance(filename, str) or filename == body:
            return ""
    return body.strip()
