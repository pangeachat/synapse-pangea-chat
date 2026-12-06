from __future__ import annotations

import logging
from typing import Awaitable, Callable, Optional

from synapse.api.errors import (
    AuthError,
    InvalidClientTokenError,
    MissingClientTokenError,
)
from synapse.http import server
from synapse.http.server import respond_with_json
from synapse.http.site import SynapseRequest
from synapse.logging.context import run_in_background
from synapse.module_api import ModuleApi
from twisted.web.resource import Resource

from synapse_pangea_chat.config import PangeaChatConfig
from synapse_pangea_chat.protected_refusal import CONTROL_BY_FIELD, CONTROL_FIELD, YOU
from synapse_pangea_chat.public_courses.get_public_courses import (
    InvalidCatalogParamError,
    central_course_admins,
    get_public_courses,
)
from synapse_pangea_chat.public_courses.is_rate_limited import (
    RateLimitError,
    is_rate_limited,
)
from synapse_pangea_chat.public_courses.types import CourseFilters

logger = logging.getLogger("synapse.module.synapse_pangea_chat.public_courses")


async def _none(_: str) -> Optional[str]:
    return None


class PublicCourses(Resource):
    isLeaf = True

    def __init__(self, api: ModuleApi, config: PangeaChatConfig):
        super().__init__()
        self._api = api
        self._config = config
        self._auth = self._api._hs.get_auth()
        self._datastores = self._api._hs.get_datastores()
        self._central_course_admins = central_course_admins(
            config.central_course_admin_user_ids, api.server_name
        )
        # The Protected course control refusing the caller, if any
        # (student_invitations.controls); set by PangeaChat.
        self.browse_refusal: Callable[[str], Awaitable[Optional[str]]] = _none

    def render_GET(self, request: SynapseRequest):
        run_in_background(self._async_render_GET, request)
        return server.NOT_DONE_YET

    async def _async_render_GET(self, request: SynapseRequest):
        try:
            requester = await self._auth.get_user_by_req(request)
            requester_id = requester.user.to_string()

            is_rate_limited(requester_id, self._config)

            control = await self.browse_refusal(requester_id)
            if control is not None:
                respond_with_json(
                    request,
                    403,
                    {
                        "error": "Browsing courses is off for this account",
                        "errcode": "M_FORBIDDEN",
                        CONTROL_FIELD: control,
                        # Browsing is refused only by the caller's own course.
                        CONTROL_BY_FIELD: YOU,
                    },
                    send_cors=True,
                )
                return

            def _get_raw_arg(key: str):
                # Synapse/Twisted request arg keys may be bytes or str depending on code path.
                return request.args.get(key.encode("utf-8")) or request.args.get(key)

            # Parse query parameters from query string
            limit_param = _get_raw_arg("limit") or [b"10"]
            if isinstance(limit_param, list):
                limit_value = limit_param[0] if limit_param else b"10"
            else:
                limit_value = limit_param

            if isinstance(limit_value, bytes):
                limit_str = limit_value.decode("utf-8", errors="ignore")
            else:
                limit_str = str(limit_value)

            try:
                limit = int(limit_str)
            # silent-ok: a non-integer limit from the caller gets the default page size
            except (ValueError, TypeError):
                limit = 10

            since_param = _get_raw_arg("since")
            since_value: Optional[str] = None
            if since_param:
                candidate = (
                    since_param[0] if isinstance(since_param, list) else since_param
                )
                if isinstance(candidate, bytes):
                    since_value = candidate.decode("utf-8", errors="ignore")
                else:
                    since_value = str(candidate)

            # Parse the optional target-language filter. There are no
            # language_of_instructions / cefr_level filters: serving them would
            # put a CMS lookup back on the read path.
            filters = CourseFilters()

            def _str_param(key: str) -> Optional[str]:
                raw = _get_raw_arg(key)
                if not raw:
                    return None
                val = raw[0] if isinstance(raw, list) else raw
                decoded = (
                    val.decode("utf-8", errors="ignore")
                    if isinstance(val, bytes)
                    else str(val)
                )
                return decoded.strip() or None

            tl = _str_param("target_language")
            if tl:
                filters["target_language"] = tl

            public_courses = await get_public_courses(
                self._datastores.main,
                self._config,
                limit,
                since_value,
                filters=filters if filters else None,
                central_course_admins=self._central_course_admins,
            )

            respond_with_json(
                request,
                200,
                public_courses,
                send_cors=True,
            )
        # silent-ok: rate limit answered 429 - the intended result
        except RateLimitError:
            respond_with_json(
                request,
                429,
                {"error": "Rate limited"},
                send_cors=True,
            )
        # silent-ok: the caller's bad cursor or filter, answered 400 (comment below)
        except InvalidCatalogParamError as e:
            # A cursor or filter the catalog cannot honor. Answering 200 with a
            # head-of-catalog or unfiltered page would look like a valid answer
            # to the request the caller actually made.
            respond_with_json(
                request,
                400,
                {"error": e.message, "errcode": "M_INVALID_PARAM"},
                send_cors=True,
            )
        # silent-ok: the caller's auth failure, answered 401 (logged at INFO)
        except (AuthError, InvalidClientTokenError, MissingClientTokenError) as e:
            logger.info("Authentication failed for room preview request: %s", e)
            respond_with_json(
                request,
                401,
                {"error": "Unauthorized", "errcode": "M_UNAUTHORIZED"},
                send_cors=True,
            )
        except Exception as e:
            logger.error("Error processing request: %s", e)
            respond_with_json(
                request,
                500,
                {"error": "Internal server error"},
                send_cors=True,
            )
