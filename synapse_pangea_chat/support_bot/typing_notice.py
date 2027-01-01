"""Shows Support as typing while the bot works on a reply.

Typing is kept by one process, which is not this one when Synapse runs
workers: the module API has no call for it, and ``started_typing`` exists only
there. So this goes through ``on_edu``, the way a typing notice from another
server reaches the process that keeps typing: run here when it is this one,
else passed on by Synapse's own request between processes.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Set

from synapse.api.constants import EduTypes
from synapse.logging.context import make_deferred_yieldable, run_in_background
from synapse.module_api import ModuleApi
from synapse.util.async_helpers import DeferredEvent, timeout_deferred

from synapse_pangea_chat.moderation.compat import reraise_if_cancelled

logger = logging.getLogger("synapse.modules.synapse_pangea_chat.support_bot")

#: Synapse drops a notice that comes this way after a minute.
_RENEW_SECONDS = 25.0

#: Synapse keeps trying to reach the other process for over a minute, and the
#: notices of a chat are sent one after another.
_SEND_TIMEOUT_SECONDS = 10.0


class TypingNotice:
    """On in a chat while any of its messages is being worked on, so one
    message's end does not clear it for the next."""

    def __init__(self, api: ModuleApi, user_id: str) -> None:
        self._api = api
        self._user_id = user_id
        self._clock = api._hs.get_clock()
        self._working_on: Dict[str, Set[str]] = {}
        #: The chats with a process sending notices, and what ends its wait.
        self._done: Dict[str, DeferredEvent] = {}

    def show(self, room_id: str, event_id: str) -> None:
        """Returns without waiting for the notice to be sent."""
        self._working_on.setdefault(room_id, set()).add(event_id)
        if room_id not in self._done:
            self._done[room_id] = DeferredEvent(self._clock)
            self._api.run_as_background_process(
                "pangea_support_bot_typing", self._keep_showing, room_id
            )

    def clear(self, room_id: str, event_id: str) -> None:
        """Safe to call again, and for a message that never showed typing."""
        events = self._working_on.get(room_id)
        if events is None:
            return
        events.discard(event_id)
        if not events:
            del self._working_on[room_id]
            self._done[room_id].set()

    async def _keep_showing(self, room_id: str) -> None:
        """One process sends every notice of a chat, so a "not typing" can
        never overtake the "typing" that follows it."""
        done = self._done[room_id]
        try:
            while room_id in self._working_on:
                done.clear()
                await self._send(room_id, True)
                await done.wait(_RENEW_SECONDS)
                if room_id not in self._working_on:
                    await self._send(room_id, False)
        finally:
            del self._done[room_id]

    async def _send(self, room_id: str, typing: bool) -> None:
        try:
            await make_deferred_yieldable(
                timeout_deferred(
                    deferred=run_in_background(self._tell_synapse, room_id, typing),
                    timeout=_SEND_TIMEOUT_SECONDS,
                    clock=self._clock,
                )
            )
        except Exception as e:
            reraise_if_cancelled(e)
            # silent-ok: logged; the reply matters more, and a notice left on
            # ends by itself
            logger.warning(
                "support bot typing=%s not shown in %s: %s",
                typing,
                room_id,
                type(e).__name__,
            )

    async def _tell_synapse(self, room_id: str, typing: bool) -> None:
        hs: Any = self._api._hs
        # Registers the handler, or the process that has it, on first use.
        hs.get_typing_handler()
        await hs.get_federation_registry().on_edu(
            EduTypes.TYPING,
            hs.hostname,
            {"room_id": room_id, "user_id": self._user_id, "typing": typing},
        )
