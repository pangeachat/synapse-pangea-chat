from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from synapse.api.constants import EventTypes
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
from synapse.types import RoomID, UserID
from twisted.web.resource import Resource

from synapse_pangea_chat.analytics_push_suppression import ANALYTICS_ROOM_TYPE
from synapse_pangea_chat.room_code.extract_body_json import extract_body_json

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig
    from synapse_pangea_chat.course_share import CourseShare

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.grant_instructor_analytics_access.grant_instructor_analytics_access"
)

MEMBERSHIP_JOIN = "join"
MEMBERSHIP_KNOCK = "knock"

COURSE_SETTINGS_STATE_EVENT_TYPE = "pangea.course_settings"
REQUIRE_ANALYTICS_ACCESS_KEY = "require_analytics_access"


class GrantInstructorAnalyticsAccess(Resource):
    isLeaf = True

    def __init__(
        self, api: ModuleApi, config: PangeaChatConfig, course_share: CourseShare
    ):
        super().__init__()
        self._api = api
        self._config = config
        self._auth = self._api._hs.get_auth()
        self._datastores = self._api._hs.get_datastores()
        self._storage_controllers = self._api._hs.get_storage_controllers()
        self._course_share = course_share

    def render_POST(self, request: SynapseRequest):
        run_in_background(self._async_render_POST, request)
        return server.NOT_DONE_YET

    async def _async_render_POST(self, request: SynapseRequest):
        try:
            requester = await self._auth.get_user_by_req(request)
            requester_id = requester.user.to_string()

            body = await extract_body_json(request)
            if not isinstance(body, dict):
                respond_with_json(
                    request,
                    400,
                    {"error": "Request body must be a JSON object"},
                    send_cors=True,
                )
                return

            mx_course_id = body.get("mx_course_id")
            if not isinstance(mx_course_id, str) or not self._is_valid_room_id(
                mx_course_id
            ):
                respond_with_json(
                    request,
                    400,
                    {"error": "'mx_course_id' must be a valid Matrix room ID"},
                    send_cors=True,
                )
                return

            mx_analytics_room_id = body.get("mx_analytics_room_id")
            if not isinstance(mx_analytics_room_id, str) or not self._is_valid_room_id(
                mx_analytics_room_id
            ):
                respond_with_json(
                    request,
                    400,
                    {
                        "error": (
                            "'mx_analytics_room_id' must be a valid Matrix room ID"
                        )
                    },
                    send_cors=True,
                )
                return

            mx_instructor_id = body.get("mx_instructor_id")
            if mx_instructor_id is not None and (
                not isinstance(mx_instructor_id, str)
                or not self._is_valid_user_id(mx_instructor_id)
            ):
                respond_with_json(
                    request,
                    400,
                    {"error": "'mx_instructor_id' must be a valid Matrix user ID"},
                    send_cors=True,
                )
                return

            if await self._membership(mx_course_id, requester_id) != MEMBERSHIP_JOIN:
                respond_with_json(
                    request,
                    403,
                    {"error": "Caller is not a joined member of mx_course_id"},
                    send_cors=True,
                )
                return

            target_create_event = (
                await self._storage_controllers.state.get_current_state_event(
                    mx_analytics_room_id, EventTypes.Create, ""
                )
            )
            if target_create_event is None:
                respond_with_json(
                    request,
                    404,
                    {"error": "Analytics room not found"},
                    send_cors=True,
                )
                return

            if target_create_event.content.get("type") != ANALYTICS_ROOM_TYPE:
                respond_with_json(
                    request,
                    403,
                    {"error": "Target room is not an analytics room"},
                    send_cors=True,
                )
                return

            if target_create_event.sender != requester_id:
                respond_with_json(
                    request,
                    403,
                    {"error": "Caller did not create the analytics room"},
                    send_cors=True,
                )
                return

            if mx_instructor_id is not None:
                # Consent gate: the student is answering an instructor's standing
                # request, and that request IS a knock on this analytics room, so
                # the knock is the consent record the grant rides on. The
                # course-level toggle is beside the point here.
                if not await self._has_knocked(mx_analytics_room_id, mx_instructor_id):
                    respond_with_json(
                        request,
                        403,
                        {"error": "Instructor has not requested analytics access"},
                        send_cors=True,
                    )
                    return
            else:
                settings_event = (
                    await self._storage_controllers.state.get_current_state_event(
                        mx_course_id, COURSE_SETTINGS_STATE_EVENT_TYPE, ""
                    )
                )
                if (
                    settings_event is None
                    or settings_event.content.get(REQUIRE_ANALYTICS_ACCESS_KEY)
                    is not True
                ):
                    respond_with_json(
                        request,
                        403,
                        {"error": "Course does not require analytics access"},
                        send_cors=True,
                    )
                    return

            # Both gates record the same thing: the student shares with the
            # COURSE. The record's follower (course_share) puts every admin of
            # it in the room, seconds after this answer, and any added later.
            shares, instructors_joined, errors = await self._share(
                mx_course_id, mx_analytics_room_id, requester_id, mx_instructor_id
            )
            if not shares:
                # Left the course, or the room, since the checks above.
                respond_with_json(
                    request,
                    403,
                    {"error": "Caller is not a joined member of mx_course_id"},
                    send_cors=True,
                )
                return

            respond_with_json(
                request,
                200,
                {
                    "mx_course_id": mx_course_id,
                    "mx_analytics_room_id": mx_analytics_room_id,
                    "instructors_joined": instructors_joined,
                    "errors": errors,
                },
                send_cors=True,
            )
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
            logger.exception("Error granting instructor analytics access")
            respond_with_json(
                request, 500, {"error": "Internal server error"}, send_cors=True
            )

    async def _share(
        self, course: str, room_id: str, student: str, asker: str | None
    ) -> tuple[bool, list[dict[str, Any]], list[dict[str, str]]]:
        """Record the share. (whether it stands, instructors_joined, errors),
        the last two as this endpoint has always answered them: ``joined`` for
        an instructor the record is about to let in."""
        errors: list[dict[str, str]] = []
        admins = await self._course_share.admins(course)
        let_in = {admin for admin in admins if admin != student}
        if asker is None:
            if student in admins:
                # A teacher's own practice is not their course's to see.
                return True, [], []
            shares = await self._course_share.joined(course, room_id, student)
        else:
            also = []
            if asker not in admins:
                # Below admin, they are let in by name while in the course.
                if await self._membership(course, asker) == MEMBERSHIP_JOIN:
                    also.append(asker)
                    let_in.add(asker)
                else:
                    errors.append(
                        {"user_id": asker, "error": "Not a member of the course"}
                    )
            shares = await self._course_share.allowed(course, room_id, student, also)
        joined = [
            {
                "user_id": user_id,
                "action": (
                    "already_joined"
                    if await self._membership(room_id, user_id) == MEMBERSHIP_JOIN
                    else "joined"
                ),
            }
            for user_id in sorted(let_in)
        ]
        return shares, joined, errors

    async def _membership(self, room_id: str, user_id: str) -> str | None:
        (
            membership,
            _,
        ) = await self._datastores.main.get_local_current_membership_for_user_in_room(
            user_id, room_id
        )
        return membership

    def _is_valid_room_id(self, room_id: str) -> bool:
        try:
            RoomID.from_string(room_id)
        # silent-ok: validation only - the caller answers 400 for an invalid id
        except Exception:
            return False
        return True

    def _is_valid_user_id(self, user_id: str) -> bool:
        try:
            UserID.from_string(user_id)
        # silent-ok: validation only - the caller answers 400 for an invalid id
        except Exception:
            return False
        return True

    async def _has_knocked(self, room_id: str, user_id: str) -> bool:
        member_event = await self._storage_controllers.state.get_current_state_event(
            room_id, EventTypes.Member, user_id
        )
        return (
            member_event is not None
            and member_event.content.get("membership") == MEMBERSHIP_KNOCK
        )
