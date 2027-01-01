"""Whether the bot stays out of a support chat, read from the chat itself.

The bot is quiet while the team's account is in the chat (``support_bot.py``,
from the room's members), and from a message a person wrote as Support until 24 hours pass
with no message from either side. Telling the team does not quiet it: until
somebody writes, the bot is the only one answering. No separate record is kept:
the messages carry their times and the bot's carry ``SUPPORT_BOT_KEY``, so the
answer survives a restart, is the same on every process, and cannot disagree
with what the user saw. A table would have to be updated on every message and
would be wrong after any message the module missed.
"""

from __future__ import annotations

from typing import Any, AsyncIterator, List, Tuple

from synapse_pangea_chat.support_bot.keys import SUPPORT_BOT_KEY

QUIET_MS = 24 * 60 * 60 * 1000

_PAGE = 100

_MESSAGES_SQL = """
    SELECT event_id, sender, origin_server_ts, stream_ordering FROM events
    WHERE room_id = ? AND type = 'm.room.message' AND stream_ordering < ?
        AND rejection_reason IS NULL
    ORDER BY stream_ordering DESC LIMIT ?
"""

_Row = Tuple[str, str, int, int]


async def person_is_answering(
    store: Any, room_id: str, support_user_id: str, event_id: str, now_ms: int
) -> bool:
    """Whether a person has taken up the chat by the message ``event_id``, sent
    at ``now_ms``. Messages that arrived after it count too: a person may have
    answered meanwhile."""
    later_ms = now_ms
    async for rows in message_pages(store, room_id):
        unbroken: List[_Row] = []
        silence_found = False
        for row in rows:
            if row[0] == event_id:
                continue
            if later_ms - row[2] >= QUIET_MS:
                silence_found = True
                break
            later_ms = min(later_ms, row[2])
            unbroken.append(row)
        ours = [r[0] for r in unbroken if r[1] == support_user_id]
        for event in (await store.get_events(ours)).values():
            # A redacted message has no content left to tell whose it was.
            if event.content and event.content.get(SUPPORT_BOT_KEY) is not True:
                return True
        if silence_found:
            break
    return False


async def message_pages(store: Any, room_id: str) -> AsyncIterator[List[_Row]]:
    """The chat's messages, newest first, a page at a time."""
    before = 2**62

    def _read(txn: Any) -> List[_Row]:
        txn.execute(_MESSAGES_SQL, (room_id, before, _PAGE))
        return [(r[0], r[1], int(r[2]), int(r[3])) for r in txn.fetchall()]

    while True:
        rows = await store.db_pool.runInteraction("pangea_support_bot_messages", _read)
        yield rows
        if len(rows) < _PAGE:
            return
        before = rows[-1][3]
