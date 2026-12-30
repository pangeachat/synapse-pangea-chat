"""Release on leave, kick or ban (SPEC §7, "Leaving"), and claim on join.

A join to a course space runs the sign-in claim for that course only
(``StudentClaims.claim_matching_for``): a student who joins by the class code
is claimed by a verified address at once, not at their next sign-in. It never
joins anyone itself: this callback runs inside Synapse's event notification,
which a new membership event could wait on, and a student removed since stays
out.

When the claimant of a joined invitation leaves the course space, or is
kicked (a ``leave`` sent by someone else) or banned from it, the invitation
becomes ``left``. The managed record stays: only graduation by a course admin
ends management (pangeachat/.github#799). Rejoining with the class code
restores nothing on the invitation: a re-invite is needed.

The same callback watches the course's ``m.room.power_levels``: a joined
claimant who stops being a course admin there becomes managed (CONTRACTS
C2.5); becoming one keeps the record. Runs as an ``on_new_event`` callback
and never raises into event persistence.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping, Tuple

from synapse_pangea_chat.joined_via import VIA_CLAIM, VIA_INSTRUCTOR
from synapse_pangea_chat.student_invitations.claim import StudentClaims, now_ms
from synapse_pangea_chat.student_invitations.protected import how_joined, prior_member
from synapse_pangea_chat.student_invitations.report import log_id, report_failure
from synapse_pangea_chat.student_invitations.store import StudentInvitationStore

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.student_invitations.membership_callback"
)

# Tuples, not sets: event content can hold any JSON, and looking up an object
# or a list in a set raises.
RELEASING_MEMBERSHIPS = ("leave", "ban")
JOIN = "join"
# Joins that claim nothing here, as ``how_joined`` names them: a claim's own,
# whose claim is already running, and an instructor's, who may be made an admin
# only after it and would be managed as a student.
NOT_CLAIMING = (VIA_CLAIM, VIA_INSTRUCTOR)


class MembershipRelease:
    def __init__(
        self, api: Any, store: StudentInvitationStore, claims: StudentClaims
    ) -> None:
        self._api = api
        self._main = api._hs.get_datastores().main
        self._store = store
        self._claims = claims

    async def on_new_event(
        self, event: Any, _state: Mapping[Tuple[str, str], Any]
    ) -> None:
        if event.type == "m.room.power_levels" and event.state_key == "":
            # A claimant who stops being a course admin becomes managed (C2.5).
            await self._claims.apply_managed_rule_in_room(event.room_id)
            return
        if event.type != "m.room.member" or not isinstance(event.state_key, str):
            return
        membership = event.content.get("membership")
        if membership == JOIN:
            await self._on_join(event)
            return
        if membership not in RELEASING_MEMBERSHIPS:
            return
        try:
            released = await self._store.release_on_leave(
                event.room_id, event.state_key, now_ms()
            )
        except Exception as error:
            report_failure(
                "student invitation release",
                error,
                room=event.room_id,
            )
            return
        if released is not None:
            logger.info(
                "Student invitation %s left: its claimant is no longer in %s",
                log_id(released),
                event.room_id,
            )

    async def _on_join(self, event: Any) -> None:
        """Runs on every join in every room: one indexed read settles a room
        with no waiting invitation, so every room that is no course."""
        room_id, user_id = event.room_id, event.state_key
        try:
            # An account of another server has no address verified here.
            if not self._api.is_mine(user_id):
                return
            if not await self._store.has_invited(room_id):
                return
            prior = await prior_member(self._main, event)
            if prior is not None and prior.content.get("membership") == JOIN:
                # A new name or picture, not a join.
                return
            via, _ = await how_joined(self._main, event)
            if via in NOT_CLAIMING:
                return
            await self._claims.claim_matching_for(user_id, room_id)
        except Exception as error:
            report_failure("student invitation check on join", error, room=room_id)
