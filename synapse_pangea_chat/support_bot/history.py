"""What was said just before a message in a support chat, so the handler can
follow a question about its own last answer."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

from synapse_pangea_chat.support_bot.quiet import message_page

HISTORY_MS = 24 * 60 * 60 * 1000
HISTORY_MAX = 20

#: Message types whose body is a caption only when it differs from the file's
#: name (Matrix media captions).
MEDIA_TYPES = frozenset({"m.image", "m.video", "m.audio", "m.file"})


async def recent_messages(
    store: Any,
    room_id: str,
    support_user_id: str,
    user_id: str,
    event_id: str,
    now_ms: int,
) -> List[Dict[str, str]]:
    """The last messages with words before ``event_id``, oldest first. Words
    only, and only the user's and Support's. A removed message has none left,
    and an edit is not a message of its own."""
    rows = await message_page(store, room_id, 2**62)
    ids = [row[0] for row in rows]
    # What arrived after the message is not what led to it.
    earlier = rows[ids.index(event_id) + 1 :] if event_id in ids else []
    roles = {user_id: "user", support_user_id: "support"}
    wanted = [r for r in earlier if r[1] in roles and now_ms - r[2] < HISTORY_MS]
    events = await store.get_events([row[0] for row in wanted])
    found: List[Dict[str, str]] = []
    for row in wanted:
        event = events.get(row[0])
        if event is None or is_edit(event.content):
            continue
        text = message_text(event.content)
        if text:
            found.append({"role": roles[row[1]], "text": text})
        if len(found) == HISTORY_MAX:
            break
    return found[::-1]


def is_edit(content: Mapping[str, Any]) -> bool:
    relation = content.get("m.relates_to")
    return isinstance(relation, Mapping) and relation.get("rel_type") == "m.replace"


def message_text(content: Mapping[str, Any]) -> str:
    """The user's words: "" for a file, picture or voice message without any."""
    body = content.get("body")
    if not isinstance(body, str):
        return ""
    if content.get("msgtype") in MEDIA_TYPES:
        filename = content.get("filename")
        if not isinstance(filename, str) or filename == body:
            return ""
    return body.strip()
