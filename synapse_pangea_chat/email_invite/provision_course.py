"""First instructor creates a course; retries only recover its original room.

Design: knock-with-code.instructions.md, "Claiming a course". Mechanics:

- The create event carries the invitation id (``MARKER``) and the room is
  associated with the invitation before completion, so a retry after a crash
  or timeout recovers that room (``recover_room``) and never creates another.
- An uncertain creation answers ``ORG.PANGEA.CLAIM_RECOVERY_REQUIRED`` (503)
  and is reconciled before anything is created again; a reservation never
  expires into another account's claim (course_invitations).
- Recovery never invites, joins or promotes: a leave, demotion or revocation
  wins even if completion was interrupted, and when the module cannot tell a
  step that never succeeded from a withdrawal it stops for an operator.
- Completion needs joined membership, admin rights and the required course
  settings verified; the room is answered in ``already_joined``, with no
  asynchronous polling response.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from copy import deepcopy

from synapse.types import create_requester

from synapse_pangea_chat.blocked_join_gate.is_blocked_by_room_admin import (
    is_blocked_by_room_admin,
)
from synapse_pangea_chat.email_invite.course_invitations import (
    invitation_kind,
    recovery_required,
    unavailable,
)
from synapse_pangea_chat.email_invite.course_missions import (
    COURSE_MISSIONS_STATE_EVENT_TYPE,
    RETRYABLE,
    CourseMissionsError,
    CourseMissionsReader,
    capture_read_failure,
)
from synapse_pangea_chat.email_invite.course_missions_rebuild import (
    CourseMissionsRebuild,
)
from synapse_pangea_chat.email_invite.course_space_defaults import (
    COURSE_OWNER_POWER_LEVEL,
    DEFAULT_SPACE_POWER_LEVELS,
    NEW_COURSE_TEACHER_MODE,
    PANGEA_COURSE_PLAN_STATE_EVENT_TYPE,
    TEACHER_MODE_STATE_EVENT_TYPE,
    build_course_plan_content,
)
from synapse_pangea_chat.joined_via import VIA_INSTRUCTOR, module_write, named
from synapse_pangea_chat.room_code.code_lookup import new_unique_code
from synapse_pangea_chat.room_code.get_inviter_user import was_previously_admin
from synapse_pangea_chat.room_code.instructor_access import (
    is_joined_instructor,
    joined_local_instructors,
)

MARKER = "org.pangea.course_invitation"


def _plain(value):
    """A plain-dict copy of a (possibly frozen) JSON-like structure."""
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


class CourseProvisioner:
    def __init__(
        self,
        api,
        invitations,
        claims,
        notifier,
        *,
        course_missions: CourseMissionsReader,
        blocked_join_gate_enabled=True,
    ):
        self.api = api
        # Builds the course space's Can-Do list at the claim, and again later
        # when the claim's read failed for a reason that may pass.
        self.course_missions = course_missions
        self.course_missions_rebuild = CourseMissionsRebuild(api, course_missions)
        self.invitations = invitations
        self.claims = claims
        self.notifier = notifier
        # The same off switch knock_with_code honours (blocked-join-gate).
        self.blocked_join_gate_enabled = blocked_join_gate_enabled

        self.store = api._hs.get_datastores().main

    async def authorized(self, invitation, user):
        if (
            invitation["status"] == "revoked"
            or invitation["claimant"] != user
            or not invitation["room_id"]
        ):
            return False
        state = await self.api.get_room_state(invitation["room_id"])
        return is_joined_instructor(state, user)

    async def recover_room(self, invitation):
        if invitation["room_id"]:
            return invitation["room_id"]

        def find(txn):
            txn.execute(
                """SELECT j.room_id, j.json FROM event_json j
                JOIN state_events s ON s.event_id = j.event_id
                WHERE s.type = 'm.room.create' AND j.json LIKE ?""",
                ("%" + invitation["invitation_id"] + "%",),
            )
            rooms = []
            for room, raw in txn.fetchall():
                event = json.loads(raw)
                if (
                    event.get("content", {}).get(MARKER) == invitation["invitation_id"]
                    and event.get("sender") == invitation["claimant"]
                ):
                    rooms.append(room)
            if len(set(rooms)) != 1:
                raise recovery_required()
            return rooms[0]

        return await self.store.db_pool.runInteraction(
            "pangea_invitation_recover_room", find
        )

    async def claim(self, invitation, user, defer_to_concurrent=False):
        """The claimed room. With ``defer_to_concurrent``, None when another
        request by the same account reserved this invitation after the caller
        read it as prepared: that request is creating the room, and recovery
        would find none yet."""
        await self.claims._ensure_table()
        # Generate before reserving: failure to find a free class code cannot
        # strand a creation operation that has not yet started.
        if invitation["status"] == "revoked" or invitation["claimant"] not in (
            None,
            user,
        ):
            raise unavailable()
        if invitation_kind(invitation) == "instructor":
            return await self.claim_instructor(invitation, user, defer_to_concurrent)
        class_code = None

        read_as_prepared = invitation["status"] == "prepared"
        if read_as_prepared:
            class_code = await new_unique_code(self.store, self.claims)
            if not class_code:
                raise recovery_required()
        invitation, create = await self.invitations.reserve_creation(
            invitation["invitation_id"], user
        )
        if invitation["status"] == "completed":
            if not await self.authorized(invitation, user):
                raise unavailable()
            return invitation["room_id"]
        if defer_to_concurrent and read_as_prepared and not create:
            return None
        if create:
            spec = invitation["specification"]
            power = deepcopy(DEFAULT_SPACE_POWER_LEVELS)
            power["users"] = {user: COURSE_OWNER_POWER_LEVEL}
            initial = [
                {
                    "type": "m.room.join_rules",
                    "state_key": "",
                    "content": {"join_rule": "knock", "access_code": class_code},
                },
                {"type": "m.room.power_levels", "state_key": "", "content": power},
                {
                    "type": PANGEA_COURSE_PLAN_STATE_EVENT_TYPE,
                    "state_key": "",
                    "content": build_course_plan_content(
                        spec["course_plan_id"], spec["target_language"]
                    ),
                },
                {
                    "type": "pangea.course_settings",
                    "state_key": "",
                    "content": {"require_analytics_access": True},
                },
                {
                    "type": TEACHER_MODE_STATE_EVENT_TYPE,
                    "state_key": "",
                    "content": dict(NEW_COURSE_TEACHER_MODE),
                },
            ]
            # The course space's Can-Do list. A course is created without one
            # rather than not at all: it reads the shared quest until a later
            # attempt writes the list (create-course-space.instructions.md).
            quest_id = spec["course_plan_id"]
            rebuild = False
            built = None
            try:
                built = await self.course_missions.read(quest_id)
            except CourseMissionsError as e:
                capture_read_failure(
                    e, quest_id, invitation_id=invitation["invitation_id"]
                )
                rebuild = e.code in RETRYABLE
            else:
                initial.append(
                    {
                        "type": COURSE_MISSIONS_STATE_EVENT_TYPE,
                        "state_key": "",
                        "content": built.content,
                    }
                )
            if spec.get("image_url"):
                initial.append(
                    {
                        "type": "m.room.avatar",
                        "state_key": "",
                        "content": {"url": spec["image_url"]},
                    }
                )
            # The marker is part of the immutable first event, not a state
            # write after create_room returns (which would leave a crash gap).
            room, _, _ = await self.api._hs.get_room_creation_handler().create_room(
                requester=create_requester(
                    user, authenticated_entity=self.api.server_name
                ),
                config={
                    "preset": "private_chat",
                    "name": spec["title"],
                    "topic": spec.get("description", ""),
                    "visibility": "private",
                    "creation_content": {
                        "type": "m.space",
                        MARKER: invitation["invitation_id"],
                    },
                    "initial_state": initial,
                },
                ratelimit=False,
            )
            if rebuild:
                self.course_missions_rebuild.schedule(room, quest_id)
            elif built is not None and built.unfinished:
                # Whole but partly ranked from the newest rows: built again
                # later, and replaced only while it is still this list.
                self.course_missions_rebuild.schedule(
                    room, quest_id, expected=built.content
                )
        else:
            room = await self.recover_room(invitation)
        await self.invitations.associate(invitation["invitation_id"], user, room)
        invitation = await self.invitations.get(invitation["invitation_id"])
        if not await self.authorized(invitation, user):
            # Never invite/join/promote in recovery. A leave or demotion must
            # win even if completion was interrupted before it was recorded.
            raise recovery_required()
        state = await self.api.get_room_state(room)
        spec = invitation["specification"]
        required = {
            "pangea.course_plan": {
                "uuid": spec["course_plan_id"],
                "l2": spec["target_language"],
            },
            "pangea.course_settings": {"require_analytics_access": True},
            "m.room.join_rules": {"join_rule": "knock"},
        }
        for kind, content in required.items():
            event = state.get((kind, ""))
            if not event or any(event.content.get(k) != v for k, v in content.items()):
                raise recovery_required()
        join = state[("m.room.join_rules", "")].content
        power = state[("m.room.power_levels", "")].content
        if (
            not join.get("access_code")
            or power.get("events", {}).get("m.space.child") != 0
        ):
            raise recovery_required()
        await self.invitations.complete(
            invitation["invitation_id"],
            user,
            room,
            self.api._hs.get_clock().time_msec(),
        )
        # The durable debt is already committed. Background loop also finds it.
        self.notifier.notify_soon(room, user)
        return room

    async def claim_instructor(self, invitation, user, defer_to_concurrent=False):
        """An additional-instructor invitation: grant instructor rights in the
        existing course and nothing more. No room is provisioned, no class
        code minted, no join rule touched, no ownership transferred and no
        share kit owed (knock-with-code.instructions.md, "Codes, share kit and
        existing courses"). A revoked invitation, a demoted winner or another
        account gets the unknown-code answer; a room with no eligible
        instructor at claim time, or rights withdrawn during a partial claim,
        answers recovery required and keeps the reservation for the winner.
        The claim does not back-fill existing students' analytics rooms; the
        operator's grant skill does (grant-instructor-analytics-access)."""
        room = invitation["room_id"]
        if not room:
            # Every instructor invitation names its room when prepared; a row
            # without one is a server fault, not a nonexistent code.
            raise recovery_required()
        state = await self.api.get_room_state(room)
        member = state.get(("m.room.member", user))
        membership = member.content.get("membership") if member else None
        # Bans and blocks are preserved, and a block is never revealed: the
        # same answer as a code that does not exist (blocked-join-gate).
        if membership == "ban" or (
            self.blocked_join_gate_enabled
            and await is_blocked_by_room_admin(self.api, room, user)
        ):
            raise unavailable()

        read_as_prepared = invitation["status"] == "prepared"
        invitation, create = await self.invitations.reserve_creation(
            invitation["invitation_id"], user
        )
        if invitation["status"] == "completed":
            if not await self.authorized(invitation, user):
                raise unavailable()
            return room
        if defer_to_concurrent and read_as_prepared and not create:
            return None
        if (
            not create
            and not is_joined_instructor(state, user)
            and await was_previously_admin(self.api, room, user)
        ):
            # Resuming a partial grant whose rights were since withdrawn: a
            # demotion or removal wins, and is never undone by the old code.
            raise recovery_required()
        if not is_joined_instructor(state, user):
            senders = joined_local_instructors(self.api, state)
            if not senders:
                raise recovery_required()
            inviter = senders[0]
            if membership != "join":
                if membership != "invite":
                    await self.api.update_room_membership(
                        sender=inviter,
                        target=user,
                        room_id=room,
                        new_membership="invite",
                    )
                # Named so a Protected course does not manage its instructor.
                with module_write():
                    await self.api.update_room_membership(
                        sender=user,
                        target=user,
                        room_id=room,
                        new_membership="join",
                        content=named(VIA_INSTRUCTOR),
                    )
                state = await self.api.get_room_state(room)
            power = state.get(("m.room.power_levels", ""))
            # Event content arrives as Synapse's immutable mapping, which cannot be
            # deep-copied (pickle refuses it); rebuild it as plain dicts instead.
            content = _plain(power.content) if power else {}
            users = dict(content.get("users", {}))
            if users.get(user, content.get("users_default", 0)) < 100:
                users[user] = 100
                content["users"] = users
                await self.api.create_and_send_event_into_room(
                    {
                        "type": "m.room.power_levels",
                        "room_id": room,
                        "sender": inviter,
                        "state_key": "",
                        "content": content,
                    }
                )
            state = await self.api.get_room_state(room)
            if not is_joined_instructor(state, user):
                raise recovery_required()
        await self.invitations.complete_instructor(
            invitation["invitation_id"],
            user,
            room,
            self.api._hs.get_clock().time_msec(),
        )
        return room
