"""Pangea's team hears of a possible self-harm message in a chat no course
owns (synapse#444, owner 2026-12-10).

Course admins see a disclosure in their course's chats, and in a direct
message the sender's courses' admins do too (`recorder`). A student in no
course, or one whose teachers miss it, still needs someone: the bot posts the
incident into its one direct message with the support account, the same room
for every alert, so no student ever sees one. Staff act on it, so the message
names the sender, the room, the incident and the flagged text; the room is
staff-only.

Sent after the verdict, in the background, once per incident in this process
(Tier 2 runs on one instance). A failure goes to Sentry without the text and
the next verdict on the incident tries again. The bot is exempt from
moderation in every deployment; an incident the alert sender wrote is never
alerted, so a deployment that does moderate it cannot loop.
"""

from typing import Any, Awaitable, Callable, Optional, Set

from synapse.util.async_helpers import Linearizer

from synapse_pangea_chat.moderation.compat import reraise_if_cancelled
from synapse_pangea_chat.moderation.incidents import Incident
from synapse_pangea_chat.moderation.log_safety import report_failure

#: Marks the message as AI moderation's, for staff tools and filters.
AI_MODERATION_KEY = "org.pangea.ai_moderation"

#: Finds or makes the direct message between two local users; its room id.
EnsureDirectMessage = Callable[[str, str], Awaitable[str]]


class SelfHarmSupportAlert:
    def __init__(
        self, api: Any, ensure_dm: EnsureDirectMessage, *, sender: str, team: str
    ) -> None:
        self._api = api
        self._ensure_dm = ensure_dm
        self._sender = sender
        self._team = team
        self._room: Optional[str] = None
        self._sent: Set[str] = set()
        # One find-or-make at a time: two alerts at once must not make two
        # rooms.
        self._finding = Linearizer(
            "pangea_self_harm_support_alert", clock=api._hs.get_clock()
        )

    def notify(self, incident: Incident) -> None:
        """Alert the team about ``incident`` once, after this returns."""
        if incident.incident_id in self._sent or incident.subject_id == self._sender:
            return
        self._sent.add(incident.incident_id)
        self._api.run_as_background_process(
            "pangea_self_harm_support_alert", self._send, incident
        )

    async def _send(self, incident: Incident) -> None:
        try:
            async with self._finding.queue("room"):
                if self._room is None:
                    self._room = await self._ensure_dm(self._sender, self._team)
                room = self._room
            await self._api.create_and_send_event_into_room(
                {
                    "type": "m.room.message",
                    "room_id": room,
                    "sender": self._sender,
                    "content": _content(incident),
                }
            )
        except Exception as exc:
            reraise_if_cancelled(exc)
            # silent-ok in that nothing else can be done from here; NOT
            # silent - reported to Sentry, without the text or any id.
            self._sent.discard(incident.incident_id)
            self._room = None
            report_failure(
                "safety.self_harm_support_alert.failed",
                "a possible self-harm message in a direct message was not "
                "sent to Pangea's team",
                exc,
            )


def _content(incident: Incident) -> dict:
    body = "\n".join(
        [
            "AI moderation: possible self-harm in a direct message.",
            f"Sender: {incident.subject_id}",
            f"Room: {incident.room_id}",
            f"Incident: {incident.incident_id}",
            f"Message: {incident.text if incident.text is not None else '(no text)'}",
        ]
    )
    return {
        "msgtype": "m.notice",
        "body": body,
        AI_MODERATION_KEY: {
            "kind": "self_harm",
            "incident_id": incident.incident_id,
            "room_id": incident.room_id,
            "sender": incident.subject_id,
        },
    }
