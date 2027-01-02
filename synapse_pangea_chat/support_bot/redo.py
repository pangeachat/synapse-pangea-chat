"""Which reply of the bot a user may have written again.

Only the bot's latest reply, once, and not one that told the user the team is
coming: that reply is the record that the team was told, and writing it again
could tell them twice. A later reply can be, while they are awaited. The app
offers the button under the same conditions.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from synapse_pangea_chat.support_bot.history import edited_id
from synapse_pangea_chat.support_bot.keys import ESCALATED_KEY, SUPPORT_BOT_KEY
from synapse_pangea_chat.support_bot.quiet import message_pages

#: The app's request, the same one it sends Pangea Bot.
REDO_TYPE = "pangea.regeneration_request"


def redo_target(content: Mapping[str, Any]) -> Optional[str]:
    relation = content.get("m.relates_to")
    target = relation.get("event_id") if isinstance(relation, Mapping) else None
    return target if isinstance(target, str) else None


def redo_reason(content: Mapping[str, Any]) -> Optional[str]:
    request = content.get(REDO_TYPE)
    reason = request.get("reason") if isinstance(request, Mapping) else None
    return reason.strip() or None if isinstance(reason, str) else None


async def redoable_reply(
    store: Any, room_id: str, support_user_id: str, target: str
) -> Optional[Any]:
    """The reply ``target``, or None when it may not be written again."""
    async for rows in message_pages(store, room_id):
        ours = [row[0] for row in rows if row[1] == support_user_id]
        events = await store.get_events(ours)
        for event_id in ours:
            event = events.get(event_id)
            if event is None or event.content.get(SUPPORT_BOT_KEY) is not True:
                continue
            replaced = edited_id(event.content)
            if replaced == target:
                return None
            if replaced is None:
                # The latest reply: the one asked about, or nothing is.
                latest = event_id == target
                escalated = event.content.get(ESCALATED_KEY) is True
                return event if latest and not escalated else None
    return None
