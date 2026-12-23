from __future__ import annotations

import logging
from typing import TYPE_CHECKING, List

from synapse.api.errors import (
    AuthError,
    InvalidClientCredentialsError,
    InvalidClientTokenError,
    MissingClientTokenError,
)
from synapse.handlers.pagination import PURGE_ROOM_ACTION_NAME
from synapse.http import server
from synapse.http.server import respond_with_json
from synapse.http.site import SynapseRequest
from synapse.logging.context import run_in_background
from synapse.module_api import ModuleApi
from twisted.web.resource import Resource

from synapse_pangea_chat.delete_room.cleanup_space_relationships import (
    cleanup_space_relationships,
)
from synapse_pangea_chat.delete_room.constants import (
    MEMBERSHIP_LEAVE,
    ROOM_DELETED_CONTENT_KEY,
    ROOM_DELETED_REASON,
)
from synapse_pangea_chat.delete_room.extract_body_json import extract_body_json
from synapse_pangea_chat.delete_room.get_room_members import get_room_members
from synapse_pangea_chat.delete_room.is_rate_limited import is_rate_limited
from synapse_pangea_chat.delete_room.user_has_highest_power_level import (
    user_has_highest_power_level,
)
from synapse_pangea_chat.joined_via import module_write

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

logger = logging.getLogger("synapse.module.synapse_pangea_chat.delete_room")


class DeleteRoom(Resource):
    isLeaf = True

    def __init__(self, api: ModuleApi, config: PangeaChatConfig):
        super().__init__()
        self._api = api
        self._config = config
        self._auth = self._api._hs.get_auth()
        self._task_scheduler = self._api._hs.get_task_scheduler()
        self._clock = self._api._hs.get_clock()

    def render_POST(self, request: SynapseRequest):
        run_in_background(self._async_render_POST, request)
        return server.NOT_DONE_YET

    async def _leave(self, user: str, room_id: str) -> bool:
        """Whether ``user`` left the room, as themselves. A module write: the
        caller's power was checked, and a managed student, who may not leave a
        Protected course on their own, must still leave a deleted one
        (``ProtectedRules``)."""
        try:
            with module_write():
                await self._api.update_room_membership(
                    user,
                    user,
                    room_id,
                    MEMBERSHIP_LEAVE,
                    content={
                        "reason": ROOM_DELETED_REASON,
                        ROOM_DELETED_CONTENT_KEY: True,
                    },
                )
            return True
        except Exception as e:
            logger.warning(
                "Failed to remove membership for %s in %s: %s", user, room_id, e
            )
            return False

    async def _async_render_POST(self, request: SynapseRequest):
        try:
            requester = await self._auth.get_user_by_req(request)
            requester_id = requester.user.to_string()
            if is_rate_limited(requester_id, self._config):
                respond_with_json(
                    request,
                    429,
                    {"error": "Rate limited"},
                    send_cors=True,
                )
                return
            # Extract body
            body = await extract_body_json(request)
            if not isinstance(body, dict):
                respond_with_json(
                    request,
                    400,
                    {"error": "Invalid JSON in request body"},
                    send_cors=True,
                )
                return

            # Validate body
            room_id = body.get("room_id", None)
            if not isinstance(room_id, str):
                respond_with_json(
                    request,
                    400,
                    {"error": "Missing or invalid room_id"},
                    send_cors=True,
                )
                return

            # Ensure requester is member of the room
            room_members_ids = await get_room_members(self._api, room_id)
            is_member = requester_id in room_members_ids
            if not is_member:
                respond_with_json(
                    request,
                    403,
                    {"error": "Forbidden. Not a member of the room"},
                    send_cors=True,
                )
                return

            # Ensure request has highest power level. A server admin is compared
            # only with joined members, so an admin who left does not block the
            # bot from clearing the room out (delete-room.instructions.md § Who
            # may delete). This gives server admins nothing new: Synapse's admin
            # API already lets them delete any room, and this routes them through
            # this endpoint's cleanup. Everyone else keeps the full comparison,
            # or a student left alone in a course chat could delete it.
            joined_members = (
                room_members_ids
                if await self._api.is_user_admin(requester_id)
                else None
            )
            if not await user_has_highest_power_level(
                self._api, requester_id, room_id, joined_members
            ):
                respond_with_json(
                    request,
                    403,
                    {"error": "Forbidden. Not the highest power level"},
                    send_cors=True,
                )

                return

            # Clean up space relationships before purging the room
            await cleanup_space_relationships(self._api, room_id, requester_id)

            # The requester last: they may ask again when a restart cuts this
            # short, which only a member may. A leave that failed is tried once
            # more; members of other servers can't be removed from here
            # (accepted: single-homeserver deployment).
            others = sorted(room_members_ids - {requester_id})
            stayed: List[str] = []
            for users in (others, [requester_id]):
                failed = [
                    user
                    for user in users
                    if not await self._leave(user, room_id) and self._api.is_mine(user)
                ]
                stayed += [
                    user for user in failed if not await self._leave(user, room_id)
                ]
            if stayed:
                # The requester is told it is deleted, yet it lives on. One
                # event for Sentry; the warnings before it say who and why.
                logger.error(
                    "Room %s outlives its deletion: %d members could not leave",
                    room_id,
                    len(stayed),
                )

            # Defer the purge so the leave events stay available for members'
            # clients to sync; without force, the purge fails safe if a local
            # user rejoins during the delay window
            await self._task_scheduler.schedule_task(
                PURGE_ROOM_ACTION_NAME,
                resource_id=room_id,
                timestamp=self._clock.time_msec()
                + self._config.delete_room_purge_delay_seconds * 1000,
            )

            logger.info(
                "Room %s deleted by %s (%d members removed, purge in %ds)",
                room_id,
                requester_id,
                len(room_members_ids),
                self._config.delete_room_purge_delay_seconds,
            )

            respond_with_json(
                request,
                200,
                {"message": "Deleted"},
                send_cors=True,
            )
        except (
            MissingClientTokenError,
            InvalidClientTokenError,
            InvalidClientCredentialsError,
            AuthError,
        ) as e:
            logger.info("Forbidden: %s", e)
            respond_with_json(
                request,
                403,
                {"error": "Forbidden"},
                send_cors=True,
            )

        except Exception as e:
            logger.error("Unexpected error: %s", e)
            respond_with_json(
                request,
                500,
                {"error": "Internal server error"},
                send_cors=True,
            )
