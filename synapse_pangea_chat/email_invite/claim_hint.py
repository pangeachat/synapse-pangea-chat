"""The public claim hint.

``POST /_synapse/client/pangea/v1/course_invitations/hint`` takes the
``invitation_id`` and ``access_code`` a claim link carries and answers the
course's name and the address it was requested from, which the app shows a
signed-out educator (create-course-space.instructions.md, "What the educator
sees"). The fields are the student invitation hint's, so the app reads one shape.

Both halves of the link are required: a course invitation's id appears in logs
and operator answers, so it must not read an address by itself. They come in the
body because the code is a credential and a query string is logged. A link whose
course can no longer be claimed, and any id and code that are not one link, get
the same 404.
"""

from __future__ import annotations

from functools import partial
from typing import Any
from uuid import UUID

from synapse.module_api import ModuleApi
from synapse.util.threepids import canonicalise_email

from synapse_pangea_chat.email_invite.course_invitations import CourseInvitationStore
from synapse_pangea_chat.notice_delivery.rate_limit import SlidingWindowRateLimiter
from synapse_pangea_chat.student_invitations.api import (
    NOT_FOUND,
    PREFIX,
    Result,
    StudentInvitationRoute,
)
from synapse_pangea_chat.student_invitations.rate_limits import limit_for

ROUTE = "course_invitations_hint"


async def claim_hint(invitations: CourseInvitationStore, body: Any) -> Result:
    link = body if isinstance(body, dict) else {}
    ident, code = link.get("invitation_id"), link.get("access_code")
    # Letters and digits, as the other code routes ask: a lone surrogate is a
    # string too, and has no digest to look up.
    if not _is_uuid(ident) or not isinstance(code, str) or not code.isalnum():
        return 404, NOT_FOUND
    found = await invitations.prepared_for_link(ident, code)
    if found is None:
        return 404, NOT_FOUND
    specification, requested, delivery = found
    address = canonicalise_email(requested)
    return 200, {
        "course_name": specification.get("title") or None,
        # Mail redirected by ``send_to`` means the educator asked us to use
        # another address, so the requesting one is not suggested to them.
        "invited_email": address if delivery in (None, address) else None,
    }


def _is_uuid(value: Any) -> bool:
    """Whether ``value`` could be an invitation id (``prepare`` makes them with
    ``uuid4``), so nothing else from a public caller reaches the database."""
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    # silent-ok: text that is not an id names no invitation, answered 404
    except ValueError:
        return False


def register_claim_hint(
    api: ModuleApi, config: Any, invitations: CourseInvitationStore
) -> None:
    burst, seconds = limit_for(config.student_invitation_rate_limits, ROUTE)
    api.register_web_resource(
        path=PREFIX + "course_invitations/hint",
        resource=StudentInvitationRoute(
            api._hs,
            ROUTE,
            "POST",
            "public",
            partial(claim_hint, invitations),
            SlidingWindowRateLimiter(
                requests_per_burst=burst, burst_duration_seconds=seconds
            ),
        ),
    )
