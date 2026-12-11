"""Integration tests for the custom user_directory/search endpoint.

Uses ``BaseSynapseE2ETest`` to spin up a local Synapse + PostgreSQL
instance with the ``PangeaChat`` module loaded.
"""

import asyncio
import json
import logging
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import psycopg2
import requests

from .base_e2e import BaseSynapseE2ETest

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    filename="synapse.log",
    filemode="w",
)

_SYNAPSE_CONFIG = {
    "user_directory": {
        "enabled": True,
        "search_all_users": True,
        "prefer_local_users": True,
        "show_locked_users": True,
    },
}


def _module_config(
    filter_search_if_missing_public_attribute: bool = True,
    user_directory_search_requests_per_burst: int = 10,
    user_directory_search_burst_duration_seconds: int = 60,
    whitelist_candidate_user_id_patterns: List[str] | None = None,
) -> dict:
    return {
        "limit_user_directory_public_attribute_search_path": "profile.user_settings.public",
        "limit_user_directory_whitelist_requester_id_patterns": [
            r"^@whitelisted_t\d+:my\.domain\.name$"
        ],
        "limit_user_directory_whitelist_candidate_user_id_patterns": (
            whitelist_candidate_user_id_patterns or []
        ),
        "limit_user_directory_filter_search_if_missing_public_attribute": (
            filter_search_if_missing_public_attribute
        ),
        "user_directory_search_requests_per_burst": user_directory_search_requests_per_burst,
        "user_directory_search_burst_duration_seconds": user_directory_search_burst_duration_seconds,
    }


class UserDirectorySearchHelpers:
    """Helpers shared by the endpoint's test classes, one class per config."""

    # ── helpers ──────────────────────────────────────────────────────

    def _endpoint(self) -> str:
        return f"{self.server_url}/_synapse/client/pangea/v1/user_directory/search"

    def _term(self, prefix: str) -> str:
        """A search term matching only this test's users named ``prefix...``.

        The directory tokenises a localpart such as ``usr0_t3`` into ``usr0``
        and ``t3``, and the search ANDs a prefix match per word, so adding the
        tag leaves out the users of every earlier test on the shared server.
        (A later test's tag, such as ``t30``, shares the prefix, but none of
        its users exist yet.)
        """
        return f"{prefix} {self.tag}"

    def _search(
        self,
        search_term: str,
        access_token: str,
        limit: int = 50,
    ) -> Dict[str, Any]:
        resp = requests.post(
            self._endpoint(),
            json={"search_term": search_term, "limit": limit},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def _search_user_ids(
        self,
        search_term: str,
        access_token: str,
        limit: int = 50,
    ) -> List[str]:
        data = self._search(search_term, access_token, limit)
        return [r["user_id"] for r in data.get("results", [])]

    async def _search_user_ids_with_retry(
        self,
        search_term: str,
        access_token: str,
        *,
        required_user_ids: List[str],
        retries: int = 180,
        delay_seconds: float = 0.5,
        nudge_room_id: Optional[str] = None,
    ) -> List[str]:
        """Poll until all required users appear in the search results.

        Synapse's user-directory updater only runs when a new event fires the
        notifier; a transiently failed run leaves the shared-rooms tables stale
        until the next event, and polling alone never creates one (observed as
        90s of empty results in the sibling spam-checker test, CI runs
        33079600680 / 33094403617). When nudge_room_id is set, send a message
        into that room between polls to re-kick the updater.
        """
        last_results: List[str] = []
        required = set(required_user_ids)
        for _ in range(retries):
            last_results = self._search_user_ids(search_term, access_token)
            if required.issubset(set(last_results)):
                return last_results
            if nudge_room_id is not None:
                requests.put(
                    f"{self.server_url}/_matrix/client/v3/rooms/{nudge_room_id}"
                    f"/send/m.room.message/{uuid.uuid4().hex}",
                    json={"msgtype": "m.text", "body": "nudge directory updater"},
                    headers={"Authorization": f"Bearer {access_token}"},
                )
            await asyncio.sleep(delay_seconds)

        return last_results

    async def _set_public(self, user_id: str, value: bool, access_token: str) -> None:
        get_resp = requests.get(
            f"{self.server_url}/_matrix/client/v3/user/{user_id}/account_data/profile",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        body: dict = {} if get_resp.status_code == 404 else get_resp.json()
        body.setdefault("user_settings", {})["public"] = value
        put_resp = requests.put(
            f"{self.server_url}/_matrix/client/v3/user/{user_id}/account_data/profile",
            json=body,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        self.assertEqual(put_resp.status_code, 200)

    def _set_locked_by_admin(
        self,
        *,
        admin_access_token: str,
        target_user_id: str,
        locked: bool,
    ) -> None:
        encoded_user_id = quote(target_user_id, safe="")
        resp = requests.put(
            f"{self.server_url}/_synapse/admin/v2/users/{encoded_user_id}",
            json={"locked": locked},
            headers={"Authorization": f"Bearer {admin_access_token}"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def _set_managed(
        self, user_id: str, status: Optional[str], *, protected: bool = True
    ) -> str:
        """Write (or, with None, delete) the student's managed record, in a
        course whose management state says ``protected``. Returns the
        management event's id."""
        course = f"!course_{uuid.uuid4().hex[:8]}:my.domain.name"
        event_id = f"$mgmt_{uuid.uuid4().hex}"
        content = json.dumps(
            {"type": "pangea.course_management", "content": {"protected": protected}}
        )
        conn = psycopg2.connect(self.database_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM pangea_managed_account WHERE user_id = %s",
                    (user_id,),
                )
                if status is not None:
                    cur.execute(
                        "INSERT INTO event_json"
                        " (event_id, room_id, internal_metadata, json)"
                        " VALUES (%s, %s, '{}', %s)",
                        (event_id, course, content),
                    )
                    cur.execute(
                        "INSERT INTO current_state_events"
                        " (event_id, room_id, type, state_key)"
                        " VALUES (%s, %s, 'pangea.course_management', '')",
                        (event_id, course),
                    )
                    cur.execute(
                        "INSERT INTO pangea_managed_account"
                        " (user_id, course_room_id, created_at_ms, status)"
                        " VALUES (%s, %s, 1, %s)",
                        (user_id, course, status),
                    )
            conn.commit()
        finally:
            conn.close()
        return event_id

    def _redact(self, event_id: str) -> None:
        conn = psycopg2.connect(self.database_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO redactions (event_id, redacts) VALUES (%s, %s)",
                    (f"$redaction_{uuid.uuid4().hex}", event_id),
                )
            conn.commit()
        finally:
            conn.close()


class TestUserDirectorySearchEndpoint(UserDirectorySearchHelpers, BaseSynapseE2ETest):
    """Tests for ``POST /_synapse/client/pangea/v1/user_directory/search``."""

    async def test_public_users_always_visible(self) -> None:
        await self.homeserver(
            module_config=_module_config(),
            synapse_config_overrides=_SYNAPSE_CONFIG,
        )

        # Create 6 users: 2 private, 2 public, 2 unset
        creds: List[Tuple[str, str]] = []
        for i in range(6):
            creds.append(await self.new_user(f"usr{i}"))

        # usr0, usr1 → private
        await self._set_public(creds[0][0], False, creds[0][1])
        await self._set_public(creds[1][0], False, creds[1][1])
        # usr2, usr3 → public
        await self._set_public(creds[2][0], True, creds[2][1])
        await self._set_public(creds[3][0], True, creds[3][1])
        # usr4, usr5 → no attribute set

        # A regular user (usr0) searches — should see only public users
        results = self._search_user_ids(self._term("usr"), creds[0][1])
        self.assertIn(creds[2][0], results)
        self.assertIn(creds[3][0], results)
        # Private and unset should NOT be visible
        self.assertNotIn(creds[1][0], results)
        self.assertNotIn(creds[4][0], results)
        self.assertNotIn(creds[5][0], results)
        # Self should never appear
        self.assertNotIn(creds[0][0], results)

    async def test_private_user_visible_via_shared_room(self) -> None:
        await self.homeserver(
            module_config=_module_config(),
            synapse_config_overrides=_SYNAPSE_CONFIG,
        )

        (user_a, token_a) = await self.new_user("sharedA")
        (user_b, token_b) = await self.new_user("sharedB")

        await self._set_public(user_a, False, token_a)
        await self._set_public(user_b, False, token_b)

        # Before sharing a room, B should NOT appear for A
        results_before = self._search_user_ids(self._term("sharedB"), token_a)
        self.assertNotIn(user_b, results_before)

        # Create a private room and invite B
        resp = requests.post(
            f"{self.server_url}/_matrix/client/v3/createRoom",
            headers={"Authorization": f"Bearer {token_a}"},
            json={"preset": "private_chat", "is_direct": True},
        )
        self.assertEqual(resp.status_code, 200)
        room_id = resp.json()["room_id"]

        requests.post(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id}/invite",
            headers={"Authorization": f"Bearer {token_a}"},
            json={"user_id": user_b},
        )
        requests.post(
            f"{self.server_url}/_matrix/client/v3/join/{room_id}",
            headers={"Authorization": f"Bearer {token_b}"},
        )

        # Now B should appear for A
        results_after = await self._search_user_ids_with_retry(
            self._term("sharedB"),
            token_a,
            required_user_ids=[user_b],
            nudge_room_id=room_id,
        )
        self.assertIn(user_b, results_after)

    async def test_managed_student_found_only_through_a_shared_room(self) -> None:
        await self.homeserver(
            module_config=_module_config(),
            synapse_config_overrides=_SYNAPSE_CONFIG,
        )
        (kid, kid_token) = await self.new_user("kidM")
        (_, stranger_token) = await self.new_user("strangerM")
        (_, classmate_token) = await self.new_user("classmateM")
        await self._set_public(kid, True, kid_token)
        self.assertIn(kid, self._search_user_ids(self._term("kidM"), stranger_token))

        self._set_managed(kid, "managed")
        self.assertNotIn(kid, self._search_user_ids(self._term("kidM"), stranger_token))

        resp = requests.post(
            f"{self.server_url}/_matrix/client/v3/createRoom",
            headers={"Authorization": f"Bearer {kid_token}"},
            json={"preset": "public_chat"},
        )
        self.assertEqual(resp.status_code, 200)
        room_id = resp.json()["room_id"]
        requests.post(
            f"{self.server_url}/_matrix/client/v3/join/{room_id}",
            headers={"Authorization": f"Bearer {classmate_token}"},
        )
        found = await self._search_user_ids_with_retry(
            self._term("kidM"),
            classmate_token,
            required_user_ids=[kid],
            nudge_room_id=room_id,
        )
        self.assertIn(kid, found)
        self.assertNotIn(kid, self._search_user_ids(self._term("kidM"), stranger_token))

        # Graduated: their own setting decides again.
        self._set_managed(kid, "graduated")
        self.assertIn(kid, self._search_user_ids(self._term("kidM"), stranger_token))

        # A record in a course that is not Protected (a seat claimed in an
        # ordinary course) does not manage them.
        self._set_managed(kid, "managed", protected=False)
        self.assertIn(kid, self._search_user_ids(self._term("kidM"), stranger_token))

        # A course whose Protected setting was redacted no longer manages them.
        event_id = self._set_managed(kid, "managed")
        self.assertNotIn(kid, self._search_user_ids(self._term("kidM"), stranger_token))
        self._redact(event_id)
        self.assertIn(kid, self._search_user_ids(self._term("kidM"), stranger_token))

    async def test_whitelisted_requester_sees_all(self) -> None:
        await self.homeserver(
            module_config=_module_config(),
            synapse_config_overrides=_SYNAPSE_CONFIG,
        )

        creds: List[Tuple[str, str]] = []
        for i in range(4):
            creds.append(await self.new_user(f"vis{i}"))
        # vis0 public, vis1 private, vis2/vis3 unset
        await self._set_public(creds[0][0], True, creds[0][1])
        await self._set_public(creds[1][0], False, creds[1][1])

        # Register whitelisted admin
        (wl_user, wl_token) = await self.new_user("whitelisted", admin=True)

        results = self._search_user_ids(self._term("vis"), wl_token)
        # Whitelisted sees ALL four users
        for uid, _ in creds:
            self.assertIn(uid, results)

    async def test_self_excluded(self) -> None:
        await self.homeserver(
            module_config=_module_config(),
            synapse_config_overrides=_SYNAPSE_CONFIG,
        )

        (user_id, token) = await self.new_user("selftest")
        await self._set_public(user_id, True, token)

        results = self._search_user_ids(self._term("selftest"), token)
        self.assertNotIn(user_id, results)

    async def test_limit_respected(self) -> None:
        await self.homeserver(
            module_config=_module_config(),
            synapse_config_overrides=_SYNAPSE_CONFIG,
        )

        # Create 5 public users
        lim_users: List[str] = []
        for i in range(5):
            (uid, tok) = await self.new_user(f"lim{i}")
            await self._set_public(uid, True, tok)
            lim_users.append(uid)

        (searcher, s_token) = await self.new_user("srch")
        await self._set_public(searcher, True, s_token)

        data = self._search(self._term("lim"), s_token, limit=2)
        self.assertEqual(len(data["results"]), 2)
        self.assertTrue(data["limited"])
        self.assertLessEqual({r["user_id"] for r in data["results"]}, set(lim_users))

    async def test_auth_required(self) -> None:
        await self.homeserver(
            module_config=_module_config(),
            synapse_config_overrides=_SYNAPSE_CONFIG,
        )

        resp = requests.post(
            self._endpoint(),
            json={"search_term": "test"},
        )
        self.assertEqual(resp.status_code, 403)

    async def test_empty_search_returns_empty(self) -> None:
        await self.homeserver(
            module_config=_module_config(),
            synapse_config_overrides=_SYNAPSE_CONFIG,
        )

        (uid, token) = await self.new_user("emptytest")

        resp = requests.post(
            self._endpoint(),
            json={"search_term": ""},
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(resp.status_code, 400)

    async def test_locked_user_visibility_respects_synapse_config(self) -> None:
        await self.homeserver(
            module_config=_module_config(),
            synapse_config_overrides=_SYNAPSE_CONFIG,
        )

        (admin_user, admin_token) = await self.new_user("adminlock", admin=True)
        (target_user, target_token) = await self.new_user("lockedtarget")
        (searcher_user, searcher_token) = await self.new_user("lockedsearcher")

        # Make users public so visibility is not blocked by profile-sharing rules.
        await self._set_public(admin_user, True, admin_token)
        await self._set_public(target_user, True, target_token)
        await self._set_public(searcher_user, True, searcher_token)

        # Lock target via Synapse admin endpoint.
        self._set_locked_by_admin(
            admin_access_token=admin_token,
            target_user_id=target_user,
            locked=True,
        )

        # _SYNAPSE_CONFIG sets show_locked_users=True, matching Synapse behavior.
        # Locked users should still be returned in search results.
        results = self._search_user_ids(self._term("lockedtarget"), searcher_token)
        self.assertIn(target_user, results)


class TestUserDirectorySearchWhitelistedCandidate(
    UserDirectorySearchHelpers, BaseSynapseE2ETest
):
    """The endpoint with a candidate user-ID allowlist configured."""

    async def test_whitelisted_candidate_visible_without_public_profile(self) -> None:
        await self.homeserver(
            module_config=_module_config(
                whitelist_candidate_user_id_patterns=[r"^@bot_t\d+:my\.domain\.name$"],
            ),
            synapse_config_overrides=_SYNAPSE_CONFIG,
        )

        (bot_user, _) = await self.new_user("bot")
        (other_bot_user, _) = await self.new_user("botfriend")
        (_, searcher_token) = await self.new_user("candidate_searcher")
        # Managed, and still visible: the allowlist wins.
        self._set_managed(bot_user, "managed")

        results = await self._search_user_ids_with_retry(
            self._term("bot"),
            searcher_token,
            required_user_ids=[bot_user],
        )
        self.assertIn(bot_user, results)
        self.assertNotIn(other_bot_user, results)


class TestUserDirectorySearchMissingAttributeVisible(
    UserDirectorySearchHelpers, BaseSynapseE2ETest
):
    """The endpoint configured to show users with no public attribute."""

    async def test_missing_attribute_not_filtered_when_config_false(self) -> None:
        await self.homeserver(
            module_config=_module_config(
                filter_search_if_missing_public_attribute=False,
                user_directory_search_requests_per_burst=120,
            ),
            synapse_config_overrides=_SYNAPSE_CONFIG,
        )

        (pub_user, pub_token) = await self.new_user("pubflag")
        (miss_user, miss_token) = await self.new_user("missflag")
        (searcher, searcher_token) = await self.new_user("searcher")

        await self._set_public(pub_user, True, pub_token)
        await self._set_public(searcher, True, searcher_token)
        # missflag: no public attribute set

        pub_results = await self._search_user_ids_with_retry(
            self._term("pubflag"),
            searcher_token,
            required_user_ids=[pub_user],
        )
        self.assertIn(pub_user, pub_results)

        miss_results = await self._search_user_ids_with_retry(
            self._term("missflag"),
            searcher_token,
            required_user_ids=[miss_user],
        )
        self.assertIn(miss_user, miss_results)
