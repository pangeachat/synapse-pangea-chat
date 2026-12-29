"""``GET /_synapse/client/pangea/v1/course_invitations/mine/claimed``: the
course invitations the caller claimed, each with the request key it was
prepared under.

Read with the caller's own token, so an account only ever learns its own
claims. The choreographer reads it to give a promised gift to whoever claimed
a course built for a promised request, which the request key names (a
booth signup's invitation is prepared under ``conference-signup:<submission
id>``): the claim is the proof, whatever address the account signed up with
(create-course-space.instructions.md).
Never the address.
"""

from __future__ import annotations

import logging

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
from twisted.web.resource import Resource

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.email_invite.claimed_course_invitation_api"
)

PATH = "/_synapse/client/pangea/v1/course_invitations/mine/claimed"


class ClaimedCourseInvitationAPI(Resource):
    isLeaf = True

    def __init__(self, api: ModuleApi, invitations):
        super().__init__()
        self._auth = api._hs.get_auth()
        self._invitations = invitations

    def render_GET(self, request: SynapseRequest):
        run_in_background(self._async_render_GET, request)
        return server.NOT_DONE_YET

    async def _async_render_GET(self, request: SynapseRequest):
        try:
            requester = await self._auth.get_user_by_req(request)
            rows = await self._invitations.claimed_by(requester.user.to_string())
            respond_with_json(request, 200, {"invitations": rows}, send_cors=True)
        except (
            MissingClientTokenError,
            InvalidClientTokenError,
            InvalidClientCredentialsError,
            AuthError,
        ):
            respond_with_json(request, 403, {"error": "Forbidden"}, send_cors=True)
        except Exception as e:
            logger.exception(
                "Error in claimed course invitations: %s", type(e).__name__
            )
            respond_with_json(
                request, 500, {"error": "Internal server error"}, send_cors=True
            )
