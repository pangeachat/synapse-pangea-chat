"""Release on leave, kick or ban (SPEC §7, "Leaving").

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

from synapse_pangea_chat.joined_via import REMOVED_BY
from synapse_pangea_chat.student_invitations.claim import StudentClaims, now_ms
from synapse_pangea_chat.student_invitations.report import log_id, report_failure
from synapse_pangea_chat.student_invitations.store import StudentInvitationStore

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.student_invitations.membership_callback"
)

RELEASING_MEMBERSHIPS = frozenset({"leave", "ban"})


class MembershipRelease:
    def __init__(self, store: StudentInvitationStore, claims: StudentClaims) -> None:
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
        if event.content.get("membership") not in RELEASING_MEMBERSHIPS:
            return
        if REMOVED_BY in event.content:
            # Taken out by a Protected course's control: put back the same way.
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
