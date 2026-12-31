"""What a picture in a support chat shows.

The choreographer describes a picture once. The description is stored in the
chat as Pangea Bot stores its own: a ``pangea.representation`` event related to
the picture.
"""

from __future__ import annotations

import base64
from typing import Any, Collection, Dict, List, Mapping, Optional

from synapse.media.filepath import MediaFilePaths
from synapse.module_api import ModuleApi
from synapse.util.iterutils import batch_iter

from synapse_pangea_chat.export_user_data.export_user_data import _media_store_path

PICTURE_TYPE = "m.image"
REPRESENTATION_TYPE = "pangea.representation"

#: The choreographer's limit, on the encoded picture.
MAX_ENCODED_BYTES = 20 * 1024 * 1024


class PictureUnavailableError(Exception):
    """The picture cannot be sent. ``reason`` says why, with nothing of it."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def stored_descriptions(
    store: Any, room_id: str, support_user_id: str, event_ids: Collection[str]
) -> Dict[str, str]:
    """The descriptions the chat holds, by picture. Only Support's: the user
    can send this event type too, and would be putting words in the bot's
    eyes."""

    def _read(txn: Any) -> List[Any]:
        rows: List[Any] = []
        for batch in batch_iter(event_ids, 100):
            marks = ",".join("?" * len(batch))
            txn.execute(
                f"""
                SELECT r.relates_to_id, e.event_id FROM event_relations AS r
                INNER JOIN events AS e ON e.event_id = r.event_id
                WHERE r.relates_to_id IN ({marks}) AND r.relation_type = ?
                    AND e.type = ? AND e.room_id = ? AND e.sender = ?
                    AND e.rejection_reason IS NULL
                ORDER BY e.stream_ordering
                """,
                (
                    *batch,
                    REPRESENTATION_TYPE,
                    REPRESENTATION_TYPE,
                    room_id,
                    support_user_id,
                ),
            )
            rows.extend(txn.fetchall())
        return rows

    if not event_ids:
        return {}
    rows = await store.db_pool.runInteraction("pangea_support_bot_pictures", _read)
    events = await store.get_events([row[1] for row in rows])
    found: Dict[str, str] = {}
    for picture_id, event_id in rows:
        event = events.get(event_id)
        text = _description(event.content) if event is not None else None
        if text:
            found[picture_id] = text
    return found


def _description(content: Mapping[str, Any]) -> Optional[str]:
    representation = content.get(REPRESENTATION_TYPE)
    itt = representation.get("itt") if isinstance(representation, Mapping) else None
    text = itt.get("description") if isinstance(itt, Mapping) else None
    return text.strip() or None if isinstance(text, str) else None


def representation_content(picture_id: str, description: str) -> Dict[str, Any]:
    """The shape Pangea Bot writes (pangea-bot ``get_image_itt.py``)."""
    return {
        REPRESENTATION_TYPE: {
            "lang": "en",
            "txt": description,
            "snt": False,
            "wrttn": False,
            "itt": {"description": description, "service": "openai"},
        },
        "m.relates_to": {"rel_type": REPRESENTATION_TYPE, "event_id": picture_id},
    }


async def encoded_picture(api: ModuleApi, store: Any, url: Any) -> str:
    """The picture as base64, read from this server's media store. Raises
    PictureUnavailableError."""
    parts = url.removeprefix("mxc://").split("/") if isinstance(url, str) else []
    if len(parts) != 2 or not url.startswith("mxc://"):
        raise PictureUnavailableError("picture_bad_address")
    server_name, media_id = parts
    if server_name != api.server_name:
        raise PictureUnavailableError("picture_not_local")
    media = await store.get_local_media(media_id)
    if media is None or media.media_length is None or media.quarantined_by:
        raise PictureUnavailableError("picture_missing")
    if (media.media_length + 2) // 3 * 4 > MAX_ENCODED_BYTES:
        raise PictureUnavailableError("picture_too_large")
    path = MediaFilePaths(_media_store_path(api._hs.config)).local_media_filepath(
        media_id
    )
    try:
        # Off the reactor: this process serves everyone.
        return await api.defer_to_thread(_read_encoded, path)
    except OSError:
        raise PictureUnavailableError("picture_unreadable") from None


def _read_encoded(path: str) -> str:
    with open(path, "rb") as file:
        return base64.b64encode(file.read()).decode("ascii")
