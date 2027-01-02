"""What was said just before a message in a support chat, so the handler can
follow a question about its own last answer."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from synapse_pangea_chat.support_bot.keys import ACCOUNT_KEY, ASKED_KEY
from synapse_pangea_chat.support_bot.pictures import PICTURE_TYPE, stored_descriptions
from synapse_pangea_chat.support_bot.quiet import message_pages

HISTORY_MS = 24 * 60 * 60 * 1000
HISTORY_MAX = 20

#: Message types whose body is a caption only when it differs from the file's
#: name (Matrix media captions).
MEDIA_TYPES = frozenset({PICTURE_TYPE, "m.video", "m.audio", "m.file"})

#: The marks of the bot's replies that the handler is given, by its names.
_MARKS = {ACCOUNT_KEY: "account_answer", ASKED_KEY: "asked_for_person"}


async def recent_messages(
    store: Any,
    room_id: str,
    support_user_id: str,
    user_id: str,
    event_id: str,
    now_ms: int,
    team_user_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """The last messages that say something before ``event_id``, oldest first,
    and only the user's and Support's, among which the team's count. A picture
    always counts: without a description, the handler is told that it was there.
    A removed message has nothing left, and an edit is not a message of its own; a
    reply Support replaced is given as it reads now."""
    roles = {user_id: "user", support_user_id: "support"}
    if team_user_id is not None:
        # The handler knows one role for the bot and for a person on the team.
        roles[team_user_id] = "support"
    replaced: Dict[str, Mapping[str, Any]] = {}
    found: List[Dict[str, Any]] = []
    # What arrived after the message is not what led to it.
    reached = False
    async for rows in message_pages(store, room_id):
        events = await store.get_events([row[0] for row in rows if row[1] in roles])
        described = await stored_descriptions(
            store,
            room_id,
            support_user_id,
            [i for i, e in events.items() if e.content.get("msgtype") == PICTURE_TYPE],
        )
        for row in rows:
            if row[0] == event_id:
                reached = True
                continue
            if reached and now_ms - row[2] >= HISTORY_MS:
                return found[::-1]
            event = events.get(row[0])
            if event is None:
                continue
            original = edited_id(event.content)
            if original is not None:
                new = event.content.get("m.new_content")
                if row[1] == support_user_id and isinstance(new, Mapping):
                    # Newest first, so the first one met is the one shown.
                    replaced.setdefault(original, new)
                continue
            if not reached:
                continue
            content = event.content
            # Another account's edit of a message changes nothing.
            if row[1] == support_user_id:
                content = replaced.get(row[0], content)
            text = message_text(content)
            message: Dict[str, Any] = {"role": roles[row[1]], "text": text}
            if row[1] == support_user_id:
                for key, name in _MARKS.items():
                    if content.get(key) is True:
                        message[name] = True
            if content.get("msgtype") == PICTURE_TYPE:
                message["has_picture"] = True
                if row[0] in described:
                    message["image_description"] = described[row[0]]
            elif not text:
                continue
            found.append(message)
            if len(found) == HISTORY_MAX:
                return found[::-1]
    return found[::-1]


def edited_id(content: Mapping[str, Any]) -> Optional[str]:
    """The message this one is an edit of, or None when it is not an edit."""
    relation = content.get("m.relates_to")
    if not isinstance(relation, Mapping) or relation.get("rel_type") != "m.replace":
        return None
    return str(relation.get("event_id"))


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
