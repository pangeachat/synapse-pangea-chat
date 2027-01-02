"""How much of one support chat the bot answers, and reads, in 24 hours.

Every answer is a paid model call that carries all the docs, and a user can hold
a long conversation. Over the reply limit the bot stops answering but the
handler still reads each message, so that danger reaches the team and ideas are
saved. At the message limit it tells the team, and then it stops reading.

Read from the chat itself, as the quiet rule is, so there is no counter: the
limits lift as the messages get older than a day.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, NamedTuple

from synapse_pangea_chat.support_bot.history import edited_id
from synapse_pangea_chat.support_bot.keys import (
    LIMIT_KEY,
    STOPPED_KEY,
    SUGGESTED_KEY,
    SUPPORT_BOT_KEY,
)
from synapse_pangea_chat.support_bot.quiet import message_pages

LIMIT_MS = 24 * 60 * 60 * 1000


class DailyLimit(Enum):
    OPEN = "open"
    #: Read, and answered only when the user must be told something.
    READ_ONLY = "read_only"
    #: The message limit is reached and the team does not know yet.
    LAST_READ = "last_read"
    #: The team was told. Nothing more is read.
    STOPPED = "stopped"


class Today(NamedTuple):
    limit: DailyLimit
    #: The user was told in the past 24 hours that the bot stopped answering.
    noted: bool = False
    #: A reply in the past 24 hours, or the shorter time asked for, suggested a
    #: next step.
    suggested: bool = False


async def daily_limit(
    store: Any,
    room_id: str,
    support_user_id: str,
    user_id: str,
    now_ms: int,
    max_replies: int,
    max_messages: int,
    suggestion_gap_ms: int = LIMIT_MS,
) -> Today:
    """For the user's message sent at ``now_ms``, which counts itself. Their
    later ones do not: messages are taken in order."""
    replies = messages = 0
    noted = stopped = suggested = False
    async for rows in message_pages(store, room_id):
        recent = [row for row in rows if now_ms - row[2] < LIMIT_MS]
        events = await store.get_events(
            [
                row[0]
                for row in recent
                if row[1] == support_user_id or (row[1] == user_id and row[2] <= now_ms)
            ]
        )
        for row in recent:
            event = events.get(row[0])
            if event is None:
                continue
            content = event.content
            if row[1] == user_id:
                # A removed message was read too. An edit never is.
                messages += edited_id(content) is None
                continue
            stopped = stopped or content.get(STOPPED_KEY) is True
            suggested = suggested or (
                bool(content.get(SUGGESTED_KEY)) and now_ms - row[2] < suggestion_gap_ms
            )
            if content.get(LIMIT_KEY) is True:
                noted = True
            # A removed reply was paid for too, and the user may remove any.
            # A reply written again is a message of its own. The bot's fixed
            # messages are no replies.
            elif not content or (
                content.get(SUPPORT_BOT_KEY) is True
                and content.get(STOPPED_KEY) is not True
            ):
                replies += 1
        if len(recent) < len(rows):
            break
    if replies < max_replies:
        limit = DailyLimit.OPEN
    elif messages < max_messages:
        limit = DailyLimit.READ_ONLY
    else:
        limit = DailyLimit.STOPPED if stopped else DailyLimit.LAST_READ
    return Today(limit, noted, suggested)
