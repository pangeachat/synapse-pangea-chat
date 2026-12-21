from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Mapping

from synapse.api.constants import EventTypes
from synapse.api.errors import (
    AuthError,
    Codes,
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

from synapse_pangea_chat.analytics_push_suppression import (
    ANALYTICS_INVITE_REASON,
    ANALYTICS_ROOM_TYPE,
    ensure_analytics_invite_push_rule,
)
from synapse_pangea_chat.blocked_join_gate import (
    server_initiated_join,
    set_membership,
)
from synapse_pangea_chat.bot_user_ids import is_probable_bot_user_id
from synapse_pangea_chat.course_member_emails.members import (
    COURSE_ADMIN_POWER_LEVEL,
)
from synapse_pangea_chat.protected_refusal import (
    CONTROL_BY_FIELD,
    CONTROL_FIELD,
    control_by,
    control_of,
)
from synapse_pangea_chat.room_code.extract_body_json import extract_body_json

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.grant_instructor_analytics_access.grant_instructor_analytics_access"
)

MEMBERSHIP_INVITE = "invite"
MEMBERSHIP_JOIN = "join"
MEMBERSHIP_KNOCK = "knock"
MEMBERSHIP_LEAVE = "leave"

# Marks on the invite a grant sends, read by graduation (pangeachat/.github#799)
# to tell the share being managed gave from one the student gave themselves.
# Only the student's own invite counts, so a mark another member writes is
# never read.
#: The student allowed this instructor's request (the consented-request gate).
ALLOWED_BY_STUDENT = "org.pangea.analytics_allowed"
#: Shared because the student is managed by this course (``managed_analytics``).
SHARED_WHILE_MANAGED_BY = "org.pangea.analytics_managed_by"
#: Shared because this course requires analytics access (the course toggle).
#: With the mark above, a course's share, which ends for an admin who stops
#: being one (``student_invitations/admin_departure.py``).
REQUIRED_BY_COURSE = "org.pangea.analytics_required_by"
COURSE_SHARE_MARKS = (SHARED_WHILE_MANAGED_BY, REQUIRED_BY_COURSE)


def sharing_course(content: Mapping[str, Any]) -> str | None:
    """The course whose share an invite with this content is: marked by a
    course and not a request the student allowed. None for any other."""
    if content.get(ALLOWED_BY_STUDENT) is True:
        return None
    for mark in COURSE_SHARE_MARKS:
        course = content.get(mark)
        if isinstance(course, str) and course:
            return course
    return None


async def leave_share(api: ModuleApi, user_id: str, room_id: str) -> None:
    """``user_id`` leaves ``room_id``, a student's analytics room a course's
    share let them into, as themselves. The departure and a share that read
    its pick again too late both leave this way and can both reach one room,
    so already gone is done."""
    try:
        await set_membership(
            api, user_id, user_id, room_id, MEMBERSHIP_LEAVE, ratelimit=False
        )
    # silent-ok: refused as not in the room, the other side's leave got there first
    except AuthError as error:
        if error.errcode != Codes.NOT_JOINED:
            raise


COURSE_SETTINGS_STATE_EVENT_TYPE = "pangea.course_settings"
REQUIRE_ANALYTICS_ACCESS_KEY = "require_analytics_access"


class GrantInstructorAnalyticsAccess(Resource):
    isLeaf = True

    def __init__(self, api: ModuleApi, config: PangeaChatConfig):
        super().__init__()
        self._api = api
        self._config = config
        self._auth = self._api._hs.get_auth()
        self._datastores = self._api._hs.get_datastores()
        self._storage_controllers = self._api._hs.get_storage_controllers()
        self._grant = InstructorGrant(api)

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

            (
                caller_membership,
                _,
            ) = await self._datastores.main.get_local_current_membership_for_user_in_room(
                requester_id, mx_course_id
            )
            if caller_membership != MEMBERSHIP_JOIN:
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

            # Both gates grant the same course-wide instructor cohort: a course
            # usually has more than one teacher, only one of them has to ask, and
            # leaving the others un-joined just reproduces the stuck-pending bug
            # one teacher over. The instructor who asked is added on top, since
            # they may sit below the cohort's power level.
            instructors_joined, errors = await self._grant.grant(
                mx_course_id=mx_course_id,
                mx_analytics_room_id=mx_analytics_room_id,
                student_id=requester_id,
                asker_id=mx_instructor_id,
                marks=(
                    {ALLOWED_BY_STUDENT: True}
                    if mx_instructor_id is not None
                    else {REQUIRED_BY_COURSE: mx_course_id}
                ),
            )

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


class InstructorGrant:
    """Admin force-joins a course's instructor cohort into a student's own
    analytics room, the inviter being the student (its creator). The caller
    has already checked the evidence that the student agreed: the endpoint's
    two gates, or the student being managed by a Protected course
    (``student_invitations/managed_analytics.py``)."""

    def __init__(self, api: ModuleApi):
        self._api = api
        self._datastores = api._hs.get_datastores()

    async def grant(
        self,
        mx_course_id: str,
        mx_analytics_room_id: str,
        student_id: str,
        asker_id: str | None = None,
        marks: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """The course's instructor cohort, plus ``asker_id`` when given, each
        force-joined; one's failure does not stop the rest. ``marks`` go on
        each invite sent (``ALLOWED_BY_STUDENT``, or a course's share).
        Returns (instructors_joined, errors) as the endpoint answers them."""
        instructor_ids = await self.course_instructor_ids(
            mx_course_id=mx_course_id, caller_id=student_id
        )
        if asker_id is not None and asker_id not in instructor_ids:
            instructor_ids = sorted([*instructor_ids, asker_id])

        instructors_joined: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for instructor_id in instructor_ids:
            try:
                action = await self.force_join_instructor(
                    mx_analytics_room_id=mx_analytics_room_id,
                    instructor_id=instructor_id,
                    inviter_id=student_id,
                    marks=marks or {},
                )
                instructors_joined.append({"user_id": instructor_id, "action": action})
            except Exception as e:
                logger.warning(
                    "Failed force-joining %s into %s: %s",
                    instructor_id,
                    mx_analytics_room_id,
                    e,
                )
                error = {
                    "user_id": instructor_id,
                    "error": str(e) or "Force-join failed",
                }
                # A Protected course's controls refused: say which control,
                # as the module's other endpoints do (protected_refusal), so
                # a deliberate refusal is not read as a fault.
                control = control_of(e)
                if control is not None:
                    error[CONTROL_FIELD] = control
                    error[CONTROL_BY_FIELD] = control_by(e)
                errors.append(error)
        return instructors_joined, errors

    async def course_instructor_ids(
        self, mx_course_id: str, caller_id: str
    ) -> list[str]:
        room_state = await self._api.get_room_state(
            room_id=mx_course_id,
            event_filter=[
                (EventTypes.Create, ""),
                (EventTypes.PowerLevels, ""),
                (EventTypes.Member, None),
            ],
        )

        create_event = room_state.get((EventTypes.Create, ""))
        power_levels_event = room_state.get((EventTypes.PowerLevels, ""))

        joined_members: set[str] = set()
        for state_event in room_state.values():
            if state_event.type != EventTypes.Member:
                continue
            if state_event.content.get("membership") != MEMBERSHIP_JOIN:
                continue
            user_id = state_event.state_key
            if not isinstance(user_id, str):
                continue
            joined_members.add(user_id)

        if not joined_members:
            return []

        users_default = 0
        users_power_levels: dict[str, Any] = {}
        creator_power_users: set[str] = set()

        if power_levels_event is not None:
            users_default = self._coerce_int(
                power_levels_event.content.get("users_default"), 0
            )
            raw_users_power_levels = power_levels_event.content.get("users", {})
            if isinstance(raw_users_power_levels, dict):
                users_power_levels = dict(raw_users_power_levels)

        if create_event is not None and getattr(
            create_event.room_version, "msc4289_creator_power_enabled", False
        ):
            creators = create_event.content.get("additional_creators", []) + [
                create_event.sender
            ]
            for creator in creators:
                if isinstance(creator, str) and creator in joined_members:
                    creator_power_users.add(creator)

        # Levels above admin rank as admin: a course's owner (admin-dash#584)
        # and its creators teach alongside its admins, one cohort, so a
        # co-teacher at 100 is not left out next to an owner at 150.
        member_powers: dict[str, int] = {}
        for member_id in joined_members:
            if member_id in creator_power_users:
                power = COURSE_ADMIN_POWER_LEVEL
            elif member_id in users_power_levels:
                power = self._coerce_int(users_power_levels[member_id], users_default)
            else:
                power = users_default
            member_powers[member_id] = min(power, COURSE_ADMIN_POWER_LEVEL)

        caller_power = member_powers.get(caller_id, users_default)

        candidates = [
            (user_id, power)
            for user_id, power in member_powers.items()
            if power > caller_power
            and user_id != caller_id
            and self._api.is_mine(user_id)
            and not is_probable_bot_user_id(user_id)
        ]
        if not candidates:
            return []

        max_power = max(power for _, power in candidates)
        return sorted(user_id for user_id, power in candidates if power == max_power)

    async def force_join_instructor(
        self,
        mx_analytics_room_id: str,
        instructor_id: str,
        inviter_id: str,
        marks: dict[str, Any] | None = None,
    ) -> str:
        """Invite ``instructor_id`` from ``inviter_id``, the student, with
        ``marks``, and join them; one already invited is only joined. A
        course's share (``sharing_course``) admits only someone the course's
        cohort still holds, read again right before the invite and once more
        after the join: an admin demoted or gone while a share is still
        running gets no invite, or leaves the room joined on the invite this
        share wrote. The departure (``student_invitations/admin_departure.py``)
        reads their rooms after the change that ended their place, and this
        reads their place after the join, so whichever reads second sees the
        other's write and the admin is left in no room. A join on an invite
        already there is the departure's to judge, by that invite's marks: it
        was in the rooms the departure read."""
        (
            current_membership,
            _,
        ) = await self._datastores.main.get_local_current_membership_for_user_in_room(
            instructor_id, mx_analytics_room_id
        )

        if current_membership == MEMBERSHIP_JOIN:
            return "already_joined"

        course = sharing_course(marks or {})
        if course is not None and not await self._holds(
            course, inviter_id, instructor_id
        ):
            return "not_instructor"

        if current_membership != MEMBERSHIP_INVITE:
            await ensure_analytics_invite_push_rule(self._api, instructor_id)
            await self._api.update_room_membership(
                sender=inviter_id,
                target=instructor_id,
                room_id=mx_analytics_room_id,
                new_membership=MEMBERSHIP_INVITE,
                content={**(marks or {}), "reason": ANALYTICS_INVITE_REASON},
            )

        await server_initiated_join(self._api, mx_analytics_room_id, instructor_id)
        if (
            course is not None
            and current_membership != MEMBERSHIP_INVITE
            and not await self._holds(course, inviter_id, instructor_id)
        ):
            await leave_share(self._api, instructor_id, mx_analytics_room_id)
            logger.info(
                "Analytics share: no longer an instructor of %s, left %s",
                course,
                mx_analytics_room_id,
            )
            return "left"
        return "joined"

    async def _holds(self, course: str, student: str, instructor: str) -> bool:
        """Whether ``course``'s cohort for ``student`` holds ``instructor``
        now: for a course with an admin, exactly its admins."""
        return instructor in await self.course_instructor_ids(
            mx_course_id=course, caller_id=student
        )

    def _coerce_int(self, value: Any, default: int) -> int:
        if value is None:
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            logger.warning("Non-integer power level %r; using %d", value, default)
            return default
