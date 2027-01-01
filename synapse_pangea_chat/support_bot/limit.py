"""How many replies the bot gives in one support chat in 24 hours.

Every answer is a paid model call that carries all the docs, and a user can hold
a long conversation. Read from the chat itself, as the quiet rule is, so there
is no counter: the limit lifts as the replies get older than a day.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from synapse_pangea_chat.support_bot.keys import LIMIT_KEY, SUPPORT_BOT_KEY
from synapse_pangea_chat.support_bot.quiet import message_pages

LIMIT_MS = 24 * 60 * 60 * 1000


class DailyLimit(Enum):
    OPEN = "open"
    #: The next message tells the team and the user.
    REACHED = "reached"
    #: Both were told in the past 24 hours.
    TOLD = "told"


async def daily_limit(
    store: Any, room_id: str, support_user_id: str, now_ms: int, limit: int
) -> DailyLimit:
    replies = 0
    told = False
    async for rows in message_pages(store, room_id):
        recent = [row for row in rows if now_ms - row[2] < LIMIT_MS]
        ours = [row[0] for row in recent if row[1] == support_user_id]
        for event in (await store.get_events(ours)).values():
            if event.content.get(LIMIT_KEY) is True:
                told = True
            # A removed reply was paid for too, and the user may remove any.
            # A reply written again is a message of its own.
            elif not event.content or event.content.get(SUPPORT_BOT_KEY) is True:
                replies += 1
        if len(recent) < len(rows):
            break
    if replies < limit:
        return DailyLimit.OPEN
    return DailyLimit.TOLD if told else DailyLimit.REACHED
