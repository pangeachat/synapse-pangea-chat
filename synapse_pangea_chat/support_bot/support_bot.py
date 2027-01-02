"""The support bot's place in the homeserver (pangeachat/.github#1197).

Every account can have a support chat: a direct chat with the Support account.
When its user writes there, this asks the choreographer's support handler and
posts the answer as Support. What the bot says, when it escalates and telling
the team are the handler's; this owns noticing the message, the quiet rule and
the post.

The hook is ``on_new_event``: it runs after the message is stored, on every
process, and Synapse awaits it, so it decides from the event and the state it
is handed and leaves the rest to a background process. One process does the
work, or every worker would answer. An answer in progress when that process
stops is lost.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Tuple

from synapse.api.constants import AccountDataTypes, EventTypes, Membership
from synapse.events import EventBase
from synapse.module_api import ModuleApi
from synapse.types import StateMap
from synapse.util.async_helpers import Linearizer
from synapse.util.duration import Duration
from synapse.util.frozenutils import unfreeze

from synapse_pangea_chat.blocked_join_gate.blocked_join_gate import set_membership
from synapse_pangea_chat.bot_user_ids import is_probable_bot_user_id
from synapse_pangea_chat.config import PangeaChatConfig
from synapse_pangea_chat.moderation.choreo_client import (
    ModerationCheckError,
    assert_no_proxy_in_front_of,
)
from synapse_pangea_chat.moderation.compat import reraise_if_cancelled
from synapse_pangea_chat.moderation.log_safety import error_site
from synapse_pangea_chat.sentry_capture import capture_message
from synapse_pangea_chat.support_bot.about_user import AboutUser
from synapse_pangea_chat.support_bot.choreo import SupportAnswer, ask_support
from synapse_pangea_chat.support_bot.formatting import formatted_content
from synapse_pangea_chat.support_bot.history import (
    MEDIA_TYPES,
    edited_id,
    message_text,
    recent_messages,
)
from synapse_pangea_chat.support_bot.keys import (
    ACCOUNT_KEY,
    ANSWERS_KEY,
    ASKED_KEY,
    DASHBOARD_KEY,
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
from synapse_pangea_chat.support_bot.limit import DailyLimit, Today, daily_limit
from synapse_pangea_chat.support_bot.next_step import NextStepFacts
from synapse_pangea_chat.support_bot.pictures import (
    PICTURE_TYPE,
    REPRESENTATION_TYPE,
    PictureUnavailableError,
    encoded_picture,
    representation_content,
    stored_descriptions,
)
from synapse_pangea_chat.support_bot.quiet import person_is_answering
from synapse_pangea_chat.support_bot.redo import (
    REDO_TYPE,
    redo_reason,
    redo_target,
    redoable_reply,
)
from synapse_pangea_chat.support_bot.typing_notice import TypingNotice

logger = logging.getLogger("synapse.modules.synapse_pangea_chat.support_bot")

#: What a person sends. Leaves out ``m.notice``, which is for automated
#: messages, so two bots never answer each other.
_ANSWERED_TYPES = MEDIA_TYPES | {"m.text", "m.emote"}

#: How many handled event ids are remembered.
_HANDLED_MAX = 1000

#: Before asking again when the choreographer could not be reached: long enough
#: for a restart, short for a user who is waiting.
_RETRY_AFTER = Duration(seconds=5)

_PROFILE_ACCOUNT_DATA_TYPE = "profile"

#: ``ensure_direct_message``'s additive m.direct write: (user, other, room).
MarkDirect = Callable[[str, str, str], Awaitable[bool]]


def _invited_text(before: bool) -> str:
    """``before``: the team was invited already, and no new invitation is seen."""
    if before:
        return "Someone from the team has already been invited to this chat"
    return "I have invited someone from the team to this chat"


def no_answer_text(
    support_email: str, *, team_invited: bool, before: bool, introduced: bool
) -> str:
    """``before``: as in ``_invited_text``. ``introduced``: the recent chat already
    holds a message from Support. As in the handler's prompt, the bot says what it
    is only when it does not."""
    return ("" if introduced else "I'm an automated assistant. ") + (
        f"I can't answer right now. {_invited_text(before)}; please give them some "
        f"time to respond. If it is urgent, email {support_email}."
        if team_invited
        else "I can't answer right now. Please try again later, or email us at "
        f"{support_email}."
    )


# These two are the handler's own English texts, word for word.
def limit_text(support_email: str) -> str:
    """For when the handler gives no note in the user's language."""
    return (
        "I have reached my limit for today in this chat and will answer again "
        "tomorrow. If you need a person before then, email "
        f"{support_email}."
    )


def stop_text(support_email: str, *, before: bool) -> str:
    """As ``limit_text``, for when the bot stops reading. The team was told."""
    return (
        f"{_invited_text(before)}. I won't read any more messages here until "
        f"tomorrow. If it is urgent, email {support_email}."
    )


class SupportBot:
    def __init__(
        self, api: ModuleApi, config: PangeaChatConfig, mark_direct: MarkDirect
    ) -> None:
        assert config.support_bot_user_id is not None
        self._api = api
        self._support = config.support_bot_user_id
        self._team = config.support_bot_team_user_id
        if self._team is not None and not api.is_mine(self._team):
            raise ValueError(
                'Config "support_bot.team_user_id" must be an account on this server'
            )
        self._email = config.support_bot_email
        self._daily_reply_limit = config.support_bot_daily_reply_limit
        self._daily_message_limit = config.support_bot_daily_message_limit
        self._choreo_base_url = config.moderation_choreo_base_url or ""
        self._choreo_token = config.moderation_choreo_access_token or ""
        self._mark_direct = mark_direct
        self._about = AboutUser(api, config)
        self._next_step = NextStepFacts(api)
        self._suggestion_gap_ms = config.support_bot_suggestion_gap_minutes * 60 * 1000
        self._store: Any = api._hs.get_datastores().main
        self._clock = api._hs.get_clock()
        # One message at a time in a chat, so a second one sees the reply to the
        # first.
        self._chats = Linearizer("pangea_support_bot", clock=self._clock)
        # The checks before that run in the order the messages came, so a later
        # message never takes its turn first.
        self._arrivals = Linearizer("pangea_support_bot_arrivals", clock=self._clock)
        self._typing = TypingNotice(api, self._support)
        # Support's m.direct is one read-modify-write list for every chat.
        self._direct = Linearizer("pangea_support_bot_direct", clock=self._clock)
        # Synapse can announce one event to a process more than once.
        self._handled: "OrderedDict[str, None]" = OrderedDict()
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
            if not self._is_users_message(event) or not self._is_support_chat(
                event.sender, state
            ):
                return
            if event.event_id in self._handled:
                return
            self._handled[event.event_id] = None
            if len(self._handled) > _HANDLED_MAX:
                self._handled.popitem(last=False)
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
        """A new message a person on this server wrote, or their request for
        another reply. Nothing the Support account sends gets further, whatever
        keys it carries."""
        if event.type not in (EventTypes.Message, REDO_TYPE) or event.is_state():
            return False
        sender = event.sender
        if (
            sender in (self._support, self._team)
            or not self._api.is_mine(sender)
            or is_probable_bot_user_id(sender)
        ):
            return False
        if event.type == REDO_TYPE:
            return True
        if event.content.get("msgtype") not in _ANSWERED_TYPES:
            return False
        # An edit is not a new question.
        return edited_id(event.content) is None

    def _is_support_chat(self, sender: str, state: StateMap[EventBase]) -> bool:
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
        # The user and Support, with or without the team. Anyone else there makes
        # it another kind of chat.
        return present - {self._team} == {sender, self._support}

    async def _answer_safely(
        self, event: EventBase, invited: bool, invited_as_direct: bool
    ) -> None:
        try:
            async with self._arrivals.queue(event.room_id):
                if not (
                    (invited and invited_as_direct)
                    or await self._is_direct(event.sender, self._support, event.room_id)
                    or await self._is_direct(self._support, event.sender, event.room_id)
                ):
                    return
                # Before waiting for a turn. An invited Support joins first.
                if not invited:
                    await self._show_typing(event)
            async with self._chats.queue(event.room_id):
                if invited:
                    await self._join(event)
                    await self._show_typing(event)
                if event.type == REDO_TYPE:
                    await self._redo(event)
                else:
                    await self._answer(event)
        except Exception as e:
            reraise_if_cancelled(e)
            self._report("answer_failed", event, e)
        finally:
            self._typing.clear(event.room_id, event.event_id)

    async def _show_typing(self, event: EventBase) -> None:
        """Only for a message the bot is going to answer."""
        if await self._stays_out(event):
            return
        limit = (await self._today(event)).limit
        # Over the limit the bot seldom answers, except a request for a person.
        if limit is DailyLimit.STOPPED or (
            limit is not DailyLimit.OPEN and not _asks_for_a_person(event)
        ):
            return
        if event.type == REDO_TYPE and await self._reply_to_redo(event) is None:
            return
        self._typing.show(event.room_id, event.event_id)

    async def _answer(self, event: EventBase) -> None:
        request = await self._request(event)
        if await self._stays_out(event):
            # The handler keeps every report. ``quiet``: only save it, with no
            # ping and no reply.
            if "report" in request:
                await self._add_picture(event, request)
                await self._ask(event, {**request, "quiet": True})
            return
        today = await self._today(event)
        limit = today.limit
        if limit is DailyLimit.STOPPED:
            return
        if limit is not DailyLimit.OPEN:
            request["over_limit"] = True
        if limit is DailyLimit.LAST_READ:
            # Only the handler can tell the team, and for this message it always
            # does. Until it has, the next message is read and tries again.
            request["last_read"] = True
        await self._add_context(event, request)
        if limit is DailyLimit.OPEN:
            await self._add_about_user(event, request, today)
            if not today.suggested and not _asks_for_a_person(event):
                await self._add_next_step_facts(event, request)
        answer = await self._ask(event, request, lambda: self._stays_out(event))
        reached = answer is not None and answer.team_reached is True
        # A person may have written while the handler was working. A reply that
        # says the team was told is still posted: it is the only record of it.
        if not reached and await self._stays_out(event):
            return
        invited_before = request.get("team_invited") is True
        if answer is None:
            # Nobody has read the message, and it may be one that needs a person.
            team_invited = await self._invite_team(event)
            text = no_answer_text(
                self._email,
                team_invited=team_invited,
                before=invited_before,
                introduced=any(
                    message["role"] == "support"
                    for message in request.get("history", ())
                ),
            )
            await self._post(event, text, {ESCALATED_KEY: True} if team_invited else {})
            return
        # Before the reply, which says so.
        if reached:
            await self._invite_team(event)
        stopping = reached and limit is DailyLimit.LAST_READ
        if answer.reply is not None:
            await self._post(event, answer.reply, _marks(answer))
        elif not stopping and not today.noted:
            note = answer.limit_note or limit_text(self._email)
            await self._post(event, note, {LIMIT_KEY: True})
        if stopping:
            note = answer.stop_note or stop_text(self._email, before=invited_before)
            await self._post(event, note, {STOPPED_KEY: True, ESCALATED_KEY: True})

    async def _redo(self, event: EventBase) -> None:
        """Answer the same message again and put the new reply in place of the
        one the user rejected, which stays when there is no new one."""
        today = await self._today(event)
        found = (
            None
            if await self._stays_out(event)
            # Over the limit there is no new reply, so the one they have stays.
            or today.limit is not DailyLimit.OPEN
            else await self._reply_to_redo(event)
        )
        if found is None:
            logger.info("support bot: no redo for %s", event.event_id)
            return
        rejected, question = found
        request = await self._request(question)
        await self._add_context(question, request, redone=rejected.event_id)
        await self._add_about_user(question, request, today)
        request["redo"] = {
            "rejected_reply": message_text(rejected.content),
            "reason": redo_reason(event.content),
        }
        answer = await self._ask(question, request, lambda: self._stays_out(event))
        if answer is None or answer.reply is None:
            return
        # As for a first reply: a person may have written meanwhile, but a ping
        # that was made is always recorded.
        reached = answer.team_reached is True
        if not reached and await self._stays_out(event):
            return
        if reached:
            await self._invite_team(event)
        await self._post(
            question,
            answer.reply,
            _marks(answer),
            instead_of=rejected.event_id,
        )

    async def _reply_to_redo(
        self, event: EventBase
    ) -> Optional[Tuple[EventBase, EventBase]]:
        """The reply the user rejected and the message it answered, or None
        when there is nothing to write again."""
        target = redo_target(event.content)
        rejected = target and await redoable_reply(
            self._store, event.room_id, self._support, target
        )
        if not rejected:
            return None
        asked_id = rejected.content.get(ANSWERS_KEY)
        question = (
            await self._store.get_event(asked_id, allow_none=True)
            if isinstance(asked_id, str)
            else None
        )
        # The user may have removed it since: there is nothing left to answer.
        if question is None or not question.content:
            return None
        return rejected, question

    async def _add_context(
        self,
        event: EventBase,
        request: Dict[str, Any],
        *,
        redone: Optional[str] = None,
    ) -> None:
        """``redone``: the reply that the answer will take the place of."""
        await self._add_picture(event, request)
        # So that the bot does not claim a new invitation, or thank the user again.
        if await self._team_membership(event.room_id) == Membership.INVITE:
            request["team_invited"] = True
        try:
            if await self._next_step.already_thanked(
                event.room_id, self._support, redone
            ):
                request["already_thanked"] = True
        except Exception as e:
            reraise_if_cancelled(e)
            self._report("thanks_unread", event, e)
        history = await recent_messages(
            self._store,
            event.room_id,
            self._support,
            event.sender,
            event.event_id,
            event.origin_server_ts,
            self._team,
        )
        if history:
            request["history"] = history

    async def _add_about_user(
        self, event: EventBase, request: Dict[str, Any], today: Today
    ) -> None:
        request["about_user"] = await self._about.read(
            event.sender,
            lambda part, e: self._report("about_user_unread", event, e, kind=part),
        )
        if today.suggested:
            request["next_step_allowed"] = False

    async def _add_next_step_facts(
        self, event: EventBase, request: Dict[str, Any]
    ) -> None:
        """What the handler works out a next step from. Without the steps it
        already suggested it suggests none, so then nothing more is read."""
        try:
            request["suggested_steps"] = await self._next_step.suggested_steps(
                event.room_id, self._support
            )
        except Exception as e:
            reraise_if_cancelled(e)
            self._report("next_step_unread", event, e, kind="suggested_steps")
            return
        request["next_step_facts"] = await self._next_step.read(
            event.sender,
            lambda part, e: self._report("next_step_unread", event, e, kind=part),
        )

    async def _add_picture(self, event: EventBase, request: Dict[str, Any]) -> None:
        """What the picture shows when the chat already says, else the picture.
        Without either the user still gets an answer, and the handler knows that
        there is a picture it cannot see."""
        if event.content.get("msgtype") != PICTURE_TYPE:
            return
        request["has_picture"] = True
        stored = await stored_descriptions(
            self._store, event.room_id, self._support, [event.event_id]
        )
        if event.event_id in stored:
            request["image_description"] = stored[event.event_id]
            return
        try:
            request["image"] = await encoded_picture(
                self._api, self._store, event.content.get("url")
            )
        except PictureUnavailableError as e:
            self._report(e.reason, event)

    async def _stays_out(self, event: EventBase) -> bool:
        """Whether the bot posts nothing for ``event`` because the team is in the
        chat or a person is answering as Support. The one place that decides it,
        which is also where typing ends when a person takes over."""
        if await self._team_membership(event.room_id) == Membership.JOIN:
            self._typing.clear(event.room_id, event.event_id)
            return True
        if _asks_for_a_person(event):
            # The control always reaches the team.
            return False
        stays_out = await person_is_answering(
            self._store,
            event.room_id,
            self._support,
            event.event_id,
            event.origin_server_ts,
        )
        if stays_out:
            self._typing.clear(event.room_id, event.event_id)
        return stays_out

    async def _team_membership(self, room_id: str) -> Optional[str]:
        if self._team is None:
            return None
        key = (EventTypes.Member, self._team)
        member = (await self._api.get_room_state(room_id, [key])).get(key)
        return None if member is None else member.content.get("membership")

    async def _invite_team(self, event: EventBase) -> bool:
        """Bring the team's account into the chat, for a reply that says it was
        asked, and return whether it is invited or there. The handler writes one
        that says it was not when its own alert failed: nobody is invited then, so
        that what the user reads is true."""
        if self._team is None:
            return False
        try:
            present = (Membership.INVITE, Membership.JOIN)
            if await self._team_membership(event.room_id) not in present:
                # Support invites for every user's chat, as it joins them.
                await set_membership(
                    self._api,
                    self._support,
                    self._team,
                    event.room_id,
                    Membership.INVITE,
                    ratelimit=False,
                )
            return True
        except Exception as e:
            reraise_if_cancelled(e)
            # The handler's reply is posted all the same: its alert has reached
            # the team, though the user sees no invitation.
            self._report("team_not_invited", event, e)
            return False

    async def _today(self, event: EventBase) -> Today:
        return await daily_limit(
            self._store,
            event.room_id,
            self._support,
            event.sender,
            event.origin_server_ts,
            self._daily_reply_limit,
            self._daily_message_limit,
            self._suggestion_gap_ms,
        )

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
        self,
        event: EventBase,
        request: Mapping[str, Any],
        stay_out: Optional[Callable[[], Awaitable[bool]]] = None,
    ) -> Optional[SupportAnswer]:
        """The handler's answer, with its description of the picture stored in
        the chat. None when it failed, which is reported.

        A handler that could not be reached is asked once more. ``stay_out``
        says whether a person took over the chat during the wait: then there is
        no second try, except to save a report."""
        try:
            try:
                answer = await self._call(request)
            except ModerationCheckError as e:
                if not e.retryable:
                    raise
                logger.warning(
                    "support bot asks again for %s: %s (%s)", event.event_id, e, e.kind
                )
                await self._clock.sleep(_RETRY_AFTER)
                if stay_out is not None and await stay_out():
                    if "report" not in request or "redo" in request:
                        return None
                    request = {**request, "quiet": True}
                    for key in (
                        "over_limit",
                        "last_read",
                        "about_user",
                        "next_step_allowed",
                        "next_step_facts",
                        "suggested_steps",
                        "team_invited",
                        "already_thanked",
                    ):
                        request.pop(key, None)
                answer = await self._call(request)
        except ModerationCheckError as e:
            self._report("handler_failed", event, e, kind=e.kind)
            return None
        if "image" in request and answer.image_description:
            try:
                await self._send(
                    event.room_id,
                    REPRESENTATION_TYPE,
                    representation_content(event.event_id, answer.image_description),
                )
            except Exception as e:
                reraise_if_cancelled(e)
                # The user still gets the reply.
                self._report("description_not_stored", event, e)
        return answer

    async def _call(self, request: Mapping[str, Any]) -> SupportAnswer:
        return await ask_support(
            request,
            self._choreo_base_url,
            self._choreo_token,
            agent=self._api.http_client.agent,
            clock=self._clock,
        )

    async def _join(self, event: EventBase) -> None:
        """Take the invitation the app sends when a user opens the chat;
        nobody else accepts it. Joining again is a no-op."""
        # Support opens every user's chat, so a limit on how fast one account
        # joins would leave a user in a busy minute with no answer.
        await set_membership(
            self._api,
            self._support,
            self._support,
            event.room_id,
            Membership.JOIN,
            ratelimit=False,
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
        self,
        event: EventBase,
        body: str,
        extra: Optional[Mapping[str, Any]] = None,
        *,
        instead_of: Optional[str] = None,
    ) -> None:
        """Post the reply to ``event``, in place of an earlier one if given."""
        content: Dict[str, Any] = {
            "msgtype": "m.text",
            "body": body,
            **(extra or {}),
            SUPPORT_BOT_KEY: True,
            ANSWERS_KEY: event.event_id,
        }
        if instead_of is not None:
            # The marks are at both levels: the quiet rule reads the event's
            # own content, and the app the new content.
            content = {
                **content,
                "m.new_content": content,
                "m.relates_to": {"rel_type": "m.replace", "event_id": instead_of},
            }
        await self._send(event.room_id, EventTypes.Message, content)

    async def _send(
        self, room_id: str, event_type: str, content: Mapping[str, Any]
    ) -> None:
        await self._api.create_and_send_event_into_room(
            {
                "type": event_type,
                "room_id": room_id,
                "sender": self._support,
                "content": content,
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


def _asks_for_a_person(event: EventBase) -> bool:
    return event.type != REDO_TYPE and event.content.get(REQUEST_PERSON_KEY) is True


def _marks(answer: SupportAnswer) -> Dict[str, Any]:
    marks: Dict[str, Any] = formatted_content(answer.reply_html)
    if answer.screen is not None:
        marks[SCREEN_KEY] = answer.screen
    if answer.destination_path is not None:
        marks[DESTINATION_KEY] = answer.destination_path
    if answer.dashboard_path is not None:
        marks[DASHBOARD_KEY] = answer.dashboard_path
    # The reply says whether the team was told.
    if answer.team_reached is True:
        marks[ESCALATED_KEY] = True
    if answer.suggested_step:
        marks[SUGGESTED_KEY] = answer.suggested_step
    if answer.account_answer:
        marks[ACCOUNT_KEY] = True
    if answer.thanked:
        marks[THANKED_KEY] = True
    if answer.asked_for_person:
        marks[ASKED_KEY] = True
    return marks
