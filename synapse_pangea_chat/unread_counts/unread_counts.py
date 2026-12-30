"""The caller's own unread count for each room they ask about, in one request.

``POST /_synapse/client/pangea/v1/unread_counts`` with the caller's own Matrix
token and ``{"rooms": [room ids]}``. Answers ``{"counts": {room id: count}}``.

A client on sliding sync has no other cheap source: Synapse's sliding sync
always reports ``notification_count`` as 0, and plain ``/sync`` only gives the
real one along with every room the account is in.

The count is the ``notification_count`` plain ``/sync`` gives the same user,
from the same Synapse function, so it equals the student app's badge. A muted
room therefore counts only what still notifies.

Only rooms the caller is joined to right now are answered. Any other id is left
out with no reason given, so the endpoint does not reveal which rooms exist.

There is no rate limit of its own: it answers only about the caller's joined
rooms, Synapse caches each count until the next message or receipt in that
room, and any caller can already make plain ``/sync`` do the same work.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional, cast

from synapse.api.errors import (
    AuthError,
    InvalidClientCredentialsError,
    InvalidClientTokenError,
    MissingClientTokenError,
)
from synapse.http import server
from synapse.http.server import respond_with_json
from synapse.http.site import SynapseRequest
from synapse.logging.context import run_in_background
from synapse.module_api import ModuleApi
from synapse.types import RoomID
from twisted.web.resource import Resource

logger = logging.getLogger("synapse.module.synapse_pangea_chat.unread_counts")

# About three times the largest list a teacher's dashboard follows (311 chats).
MAX_ROOMS = 1000


class UnreadCounts(Resource):
    isLeaf = True

    def __init__(self, api: ModuleApi):
        super().__init__()
        self._auth = api._hs.get_auth()
        self._datastores = api._hs.get_datastores()
        # With push turned off on the server, plain /sync answers 0 for every
        # room without reading what was stored before. So does this.
        self._push_enabled = api._hs.config.push.enable_push

    def render_POST(self, request: SynapseRequest):
        run_in_background(self._async_render_POST, request)
        return server.NOT_DONE_YET

    async def _async_render_POST(self, request: SynapseRequest) -> None:
        try:
            requester = await self._auth.get_user_by_req(request)
            caller_id = requester.user.to_string()

            room_ids = parse_room_ids(request.content.read())
            if room_ids is None:
                respond_with_json(
                    request,
                    400,
                    {
                        "error": f"'rooms' must be a list of at most {MAX_ROOMS} "
                        "valid Matrix room IDs",
                        "errcode": "M_INVALID_PARAM",
                    },
                    send_cors=True,
                )
                return

            counts = await self._counts(caller_id, room_ids)
            respond_with_json(request, 200, {"counts": counts}, send_cors=True)

        # silent-ok: the caller's auth failure, answered 401 (logged at INFO)
        except (
            MissingClientTokenError,
            InvalidClientTokenError,
            InvalidClientCredentialsError,
            AuthError,
        ) as e:
            logger.info("Authentication failed: %s", e)
            respond_with_json(
                request,
                401,
                {"error": "Unauthorized", "errcode": "M_UNAUTHORIZED"},
                send_cors=True,
            )
        except Exception:
            logger.exception("Error reading unread counts")
            respond_with_json(
                request, 500, {"error": "Internal server error"}, send_cors=True
            )

    async def _counts(self, user_id: str, room_ids: List[str]) -> Dict[str, int]:
        # Cast: Synapse's @cached methods are opaque to mypy without
        # Synapse's own mypy plugin.
        store = cast(Any, self._datastores.main)
        joined = await store.get_rooms_for_user(user_id)
        counts: Dict[str, int] = {}
        # One room after another, so one request holds one database connection.
        for room_id in room_ids:
            if room_id not in joined:
                continue
            if not self._push_enabled:
                counts[room_id] = 0
                continue
            notifs = await store.get_unread_event_push_actions_by_room_for_user(
                room_id, user_id
            )
            # Threads are added in, as plain /sync does for a client that does
            # not ask for them separately. The student app does not.
            counts[room_id] = notifs.main_timeline.notify_count + sum(
                thread.notify_count for thread in notifs.threads.values()
            )
        return counts


def parse_room_ids(raw: bytes) -> Optional[List[str]]:
    """The distinct room ids asked about, or None when the body is not
    ``{"rooms": [...]}`` with at most ``MAX_ROOMS`` valid ids."""
    try:
        body = json.loads(raw)
    # silent-ok: malformed body - the caller answers 400
    except ValueError:
        return None
    rooms = body.get("rooms") if isinstance(body, dict) else None
    if not isinstance(rooms, list) or len(rooms) > MAX_ROOMS:
        return None
    if not all(
        isinstance(room_id, str) and RoomID.is_valid(room_id) for room_id in rooms
    ):
        return None
    return list(dict.fromkeys(rooms))
