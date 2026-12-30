import logging
from typing import Any, Dict, Optional

import requests

from .base_e2e import BaseSynapseE2ETest

logger = logging.getLogger(__name__)

MODULE_CONFIG = {
    "room_preview_state_event_types": [
        "pangea.activity_plan",
        "pangea.activity_roles",
    ],
    # The suite makes more GETs than the default 10-per-burst allows.
    "room_preview_requests_per_burst": 1000,
}

# The many-children scenario creates well over the old client-side hierarchy
# page size in rooms; lift the message ratelimits so setup isn't throttled.
SYNAPSE_CONFIG_OVERRIDES = {
    "rc_message": {"per_second": 1000, "burst_count": 100000},
    "rc_joins": {
        "local": {"per_second": 1000, "burst_count": 100000},
        "remote": {"per_second": 1000, "burst_count": 100000},
    },
}

# Comfortably past the 100-room hierarchy page the old client-side discovery
# was limited to (the pangeachat/client#7982 miss).
MANY_CHILDREN_COUNT = 110


class TestActivitySessionPreviewsE2E(BaseSynapseE2ETest):
    async def test_activity_session_previews(self) -> None:
        await self.homeserver(
            module_config=MODULE_CONFIG,
            synapse_config_overrides=SYNAPSE_CONFIG_OVERRIDES,
        )
        member_id, member_token = await self.new_user("member")
        outsider_id, outsider_token = await self.new_user("outsider")
        self._server_name = member_id.split(":", 1)[1]

        self.previews_url = (
            f"{self.server_url}/_synapse/client/pangea/v1/activity_session_previews"
        )

        # One space with a mixed set of children: two sessions for two
        # different activities, a plain chat, and a removed session.
        space_id = await self._create_space(member_token)
        session_1 = await self._create_session_room(member_token, "act-1")
        session_2 = await self._create_session_room(member_token, "act-2")
        chat = await self.create_private_room(member_token)
        removed = await self._create_session_room(member_token, "act-removed")
        for child in (session_1, session_2, chat, removed):
            self._add_child(member_token, space_id, child)
        self._remove_child(member_token, space_id, removed)

        await self._test_returns_only_session_children(
            member_token, space_id, session_1, session_2, chat, removed
        )
        await self._test_activity_scope(member_token, space_id, session_1, session_2)
        await self._test_preview_shape(member_token, space_id, session_1)
        await self._test_non_member_space_dropped(outsider_token, space_id)
        await self._test_mixed_membership_batch(
            member_token, outsider_id, outsider_token, space_id, session_1
        )
        await self._test_no_rooms_param(member_token)
        await self._test_many_children_all_found(member_token)
        await self._test_pending_invites(
            member_id, member_token, outsider_token, space_id
        )
        await self._test_live_only(member_id, member_token, outsider_id)
        await self._test_unjoinable_session_hidden(member_token)

    # --- scenario helpers -------------------------------------------------

    async def _test_returns_only_session_children(
        self,
        token: str,
        space_id: str,
        session_1: str,
        session_2: str,
        chat: str,
        removed: str,
    ) -> None:
        """Sessions come back; the chat child, the removed session child, and
        the space itself do not."""
        rooms = self._get_previews(token, rooms=space_id)
        self.assertEqual(set(rooms.keys()), {session_1, session_2})
        self.assertNotIn(chat, rooms)
        self.assertNotIn(removed, rooms)
        self.assertNotIn(space_id, rooms)

    async def _test_activity_scope(
        self, token: str, space_id: str, session_1: str, session_2: str
    ) -> None:
        """?activity narrows to that activity's sessions only."""
        rooms = self._get_previews(token, rooms=space_id, activity="act-1")
        self.assertEqual(set(rooms.keys()), {session_1})

        rooms = self._get_previews(token, rooms=space_id, activity="act-none")
        self.assertEqual(rooms, {})

    async def _test_preview_shape(
        self, token: str, space_id: str, session_1: str
    ) -> None:
        """The per-room payload is room_preview's shape: event type ->
        state key -> event JSON, with the activity plan projected to its
        reference keys."""
        rooms = self._get_previews(token, rooms=space_id)
        plan_event = rooms[session_1]["pangea.activity_plan"]["default"]
        self.assertEqual(plan_event["content"], {"activity_id": "act-1"})

    async def _test_non_member_space_dropped(
        self, outsider_token: str, space_id: str
    ) -> None:
        """A caller not joined to the space gets nothing for it — silently,
        not an error."""
        rooms = self._get_previews(outsider_token, rooms=space_id)
        self.assertEqual(rooms, {})

    async def _test_mixed_membership_batch(
        self,
        member_token: str,
        outsider_id: str,
        outsider_token: str,
        member_only_space: str,
        member_only_session: str,
    ) -> None:
        """In a batch mixing member and non-member spaces, only the member
        spaces answer."""
        shared_space = await self._create_space(member_token)
        shared_session = await self._create_session_room(member_token, "act-shared")
        self._add_child(member_token, shared_space, shared_session)
        self.assertTrue(
            await self.invite_user_to_room(shared_space, outsider_id, member_token)
        )
        self.assertTrue(await self.accept_room_invitation(shared_space, outsider_token))

        rooms = self._get_previews(
            outsider_token, rooms=f"{member_only_space},{shared_space}"
        )
        self.assertEqual(set(rooms.keys()), {shared_session})
        self.assertNotIn(member_only_session, rooms)

    async def _test_no_rooms_param(self, token: str) -> None:
        response = requests.get(
            self.previews_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"rooms": {}})

    async def _test_many_children_all_found(self, token: str) -> None:
        """A space with more children than the old client-side hierarchy page
        limit still returns every session — the #7982 regression, server-side.
        The session is added last so it sits past any first 'page'."""
        big_space = await self._create_space(token)
        for _ in range(MANY_CHILDREN_COUNT):
            chat = await self.create_private_room(token)
            self._add_child(token, big_space, chat)
        late_session = await self._create_session_room(token, "act-late")
        self._add_child(token, big_space, late_session)

        rooms = self._get_previews(token, rooms=big_space)
        self.assertEqual(set(rooms.keys()), {late_session})

    async def _test_pending_invites(
        self,
        member_id: str,
        member_token: str,
        outsider_token: str,
        space_id: str,
    ) -> None:
        """A session lists who holds a pending invite to it, read afresh each
        time (a joined invitee drops off even from the cached room), only to a
        caller joined to the session itself, and the plain room preview never
        carries the list."""
        invitee_id, invitee_token = await self.new_user("invitee")
        session = await self._create_session_room(
            member_token,
            "act-invite",
            roles={"r1": {"user_id": member_id}},
        )
        self._add_child(member_token, space_id, session)
        rooms = self._get_previews(member_token, rooms=space_id, activity="act-invite")
        self.assertEqual(rooms[session]["invited"], [])

        self.assertTrue(
            await self.invite_user_to_room(session, invitee_id, member_token)
        )
        rooms = self._get_previews(member_token, rooms=space_id, activity="act-invite")
        self.assertEqual(rooms[session]["invited"], [invitee_id])
        self.assertEqual(rooms[session]["membership_summary"], {member_id: "join"})

        # Anyone can link a known session into a space of their own; they get
        # its preview as before, but not who was invited to it.
        own_space = await self._create_space(outsider_token)
        self._add_child(outsider_token, own_space, session)
        linked = self._get_previews(
            outsider_token, rooms=own_space, activity="act-invite"
        )
        self.assertNotIn("invited", linked[session])
        member_view = dict(rooms[session])
        member_view.pop("invited")
        self.assertEqual(linked[session], member_view)

        plain = requests.get(
            f"{self.server_url}/_synapse/client/unstable/org.pangea/room_preview",
            headers={"Authorization": f"Bearer {member_token}"},
            params={"rooms": session},
            timeout=10,
        )
        self.assertEqual(plain.status_code, 200)
        self.assertNotIn("invited", plain.json()["rooms"][session])

        self.assertTrue(await self.accept_room_invitation(session, invitee_token))
        rooms = self._get_previews(member_token, rooms=space_id, activity="act-invite")
        self.assertEqual(rooms[session]["invited"], [])

    async def _test_live_only(
        self, member_id: str, member_token: str, outsider_id: str
    ) -> None:
        """?live=true keeps only sessions someone seated is still in and has
        not finished; without it every session comes back. ?active_since
        drops sessions whose seats changed before then and lists
        followed_rooms."""
        space = await self._create_space(member_token)
        live = await self._create_session_room(
            member_token, "act-live", roles={"r1": {"user_id": member_id}}
        )
        finished = await self._create_session_room(
            member_token,
            "act-live",
            roles={"r1": {"user_id": member_id, "finished_at": "2026-12-01T00:00:00Z"}},
        )
        # The seat holder is not in the room: abandoned.
        abandoned = await self._create_session_room(
            member_token, "act-live", roles={"r1": {"user_id": outsider_id}}
        )
        no_seats = await self._create_session_room(member_token, "act-live")
        for child in (live, finished, abandoned, no_seats):
            self._add_child(member_token, space, child)

        everything = self._get_previews(member_token, rooms=space)
        self.assertEqual(set(everything), {live, finished, abandoned, no_seats})

        body = self._get_body(member_token, rooms=space, live="true")
        self.assertEqual(set(body["rooms"]), {live})
        self.assertNotIn("followed_rooms", body)

        body = self._get_body(member_token, rooms=space, live="true", active_since="0")
        self.assertEqual(set(body["rooms"]), {live})
        self.assertEqual(set(body["followed_rooms"]), {live, finished, abandoned})

        far_future = str(2**53)
        body = self._get_body(
            member_token, rooms=space, live="true", active_since=far_future
        )
        self.assertEqual(body, {"rooms": {}, "followed_rooms": []})

        response = requests.get(
            self.previews_url,
            headers={"Authorization": f"Bearer {member_token}"},
            params={"rooms": space, "live": "true", "active_since": "soon"},
            timeout=10,
        )
        self.assertEqual(response.status_code, 400)

    async def _test_unjoinable_session_hidden(self, teacher_token: str) -> None:
        """Once the only member who may invite leaves a session, a coursemate
        who is not in it stops being offered it (their join could only fail),
        while the member still inside and the course's admin keep it (#125)."""
        _, host_token = await self.new_user("host")
        peer_id, peer_token = await self.new_user("peer")
        _, learner_token = await self.new_user("coursemate")
        space = await self._create_space(teacher_token)
        for user_token in (host_token, peer_token, learner_token):
            self._invite_and_join(teacher_token, user_token, space)

        response = requests.post(
            f"{self.server_url}/_matrix/client/v3/createRoom",
            headers={"Authorization": f"Bearer {host_token}"},
            json={
                "visibility": "private",
                "preset": "private_chat",
                "power_level_content_override": {"invite": 50},
                "initial_state": [
                    {
                        "type": "pangea.activity_plan",
                        "state_key": "",
                        "content": {"activity_id": "act-stuck"},
                    },
                    {
                        "type": "pangea.activity_roles",
                        "state_key": "",
                        "content": {"roles": {"r1": {"user_id": peer_id}}},
                    },
                    {
                        "type": "m.room.join_rules",
                        "state_key": "",
                        "content": {
                            "join_rule": "restricted",
                            "allow": [{"type": "m.room_membership", "room_id": space}],
                        },
                    },
                ],
            },
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        session = response.json()["room_id"]
        self._add_child(teacher_token, space, session)
        self._join(peer_token, session)

        # The host is in the room and may invite: a coursemate is offered it,
        # and nothing says it is closed.
        offered = self._get_previews(learner_token, rooms=space)
        self.assertEqual(set(offered), {session})
        self.assertNotIn("closed_to_new_members", offered[session])
        self.assertNotIn(
            "closed_to_new_members", self._get_room_preview(learner_token, session)
        )

        response = requests.post(
            f"{self.server_url}/_matrix/client/v3/rooms/{session}/leave",
            headers={"Authorization": f"Bearer {host_token}"},
            json={},
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)

        # Nobody left may invite, so the coursemate's join can only fail...
        response = requests.post(
            f"{self.server_url}/_matrix/client/v3/join/{session}",
            headers={"Authorization": f"Bearer {learner_token}"},
            json={},
            timeout=10,
        )
        self.assertNotEqual(response.status_code, 200)
        # ...and neither read offers it to them.
        self.assertEqual(self._get_previews(learner_token, rooms=space), {})
        body = self._get_body(learner_token, rooms=space, live="true", active_since="0")
        self.assertEqual(body["rooms"], {})
        self.assertEqual(body["followed_rooms"], [session])
        # The member inside and the course's admin still see it, live, marked
        # as closed to new members.
        for token in (peer_token, teacher_token):
            kept = self._get_previews(token, rooms=space)
            self.assertEqual(set(kept), {session})
            self.assertIs(kept[session]["closed_to_new_members"], True)
            body = self._get_body(token, rooms=space, live="true")
            self.assertEqual(set(body["rooms"]), {session})
            self.assertIs(body["rooms"][session]["closed_to_new_members"], True)
        # The plain room preview, which a ping or a push is opened from, says
        # so to anyone.
        self.assertIs(
            self._get_room_preview(learner_token, session)["closed_to_new_members"],
            True,
        )

    def _get_room_preview(self, token: str, room_id: str) -> Dict[str, Any]:
        response = requests.get(
            f"{self.server_url}/_synapse/client/unstable/org.pangea/room_preview",
            headers={"Authorization": f"Bearer {token}"},
            params={"rooms": room_id},
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        return response.json()["rooms"][room_id]

    def _join(self, token: str, room_id: str) -> None:
        response = requests.post(
            f"{self.server_url}/_matrix/client/v3/join/{room_id}",
            headers={"Authorization": f"Bearer {token}"},
            json={},
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)

    def _invite_and_join(self, inviter_token: str, token: str, room_id: str) -> None:
        whoami = requests.get(
            f"{self.server_url}/_matrix/client/v3/account/whoami",
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )
        self.assertEqual(whoami.status_code, 200)
        response = requests.post(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id}/invite",
            headers={"Authorization": f"Bearer {inviter_token}"},
            json={"user_id": whoami.json()["user_id"]},
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        self._join(token, room_id)

    # --- request helpers --------------------------------------------------

    def _get_previews(
        self, token: str, *, rooms: str, activity: Optional[str] = None
    ) -> Dict[str, Any]:
        params: Dict[str, str] = {"rooms": rooms}
        if activity is not None:
            params["activity"] = activity
        response = requests.get(
            self.previews_url,
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        return response.json()["rooms"]

    def _get_body(self, token: str, **params: str) -> Dict[str, Any]:
        response = requests.get(
            self.previews_url,
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    async def _create_space(self, token: str) -> str:
        response = requests.post(
            f"{self.server_url}/_matrix/client/v3/createRoom",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "visibility": "private",
                "preset": "private_chat",
                "creation_content": {"type": "m.space"},
            },
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        return response.json()["room_id"]

    async def _create_session_room(
        self,
        token: str,
        activity_id: str,
        roles: Optional[Dict[str, Any]] = None,
    ) -> str:
        initial_state: list[Dict[str, Any]] = [
            {
                "type": "pangea.activity_plan",
                "state_key": "",
                "content": {"activity_id": activity_id},
            }
        ]
        if roles is not None:
            initial_state.append(
                {
                    "type": "pangea.activity_roles",
                    "state_key": "",
                    "content": {"roles": roles},
                }
            )
        response = requests.post(
            f"{self.server_url}/_matrix/client/v3/createRoom",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "visibility": "private",
                "preset": "private_chat",
                "initial_state": initial_state,
            },
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        return response.json()["room_id"]

    def _put_child_state(
        self, token: str, space_id: str, child_id: str, content: Dict[str, Any]
    ) -> None:
        response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{space_id}"
            f"/state/m.space.child/{child_id}",
            headers={"Authorization": f"Bearer {token}"},
            json=content,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)

    def _add_child(self, token: str, space_id: str, child_id: str) -> None:
        self._put_child_state(token, space_id, child_id, {"via": [self._server_name]})

    def _remove_child(self, token: str, space_id: str, child_id: str) -> None:
        # Removing a space child is writing an empty m.space.child event.
        self._put_child_state(token, space_id, child_id, {})
