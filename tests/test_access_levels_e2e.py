"""An account listed for the content level calls the content endpoints without
being a server admin; an account that is not listed is refused."""

from __future__ import annotations

from typing import Any, List, Optional, Tuple

import requests

from .base_e2e import SERVER_NAME, BaseSynapseE2ETest

SERVICE_LOCALPART = "content_service"
BASE = "/_synapse/client/pangea/v1/"

# (method, path, body): one call per content endpoint family, each answered 200
# for a caller who is let in.
CONTENT_CALLS: List[Tuple[str, str, Optional[Any]]] = [
    ("GET", "activity_usage/activities", None),
    ("GET", "quest_courses/spaces", None),
    ("POST", "find_user_by_email", {"address": "nobody@example.com"}),
]


class TestAccessLevelsE2E(BaseSynapseE2ETest):
    def _call(
        self, method: str, path: str, token: str, body: Optional[Any]
    ) -> requests.Response:
        return requests.request(
            method,
            self.server_url + BASE + path,
            json=body,
            headers={"Authorization": f"Bearer {token}"},
        )

    async def test_content_level_opens_the_content_endpoints_and_nothing_else(
        self,
    ) -> None:
        await self.homeserver(
            module_config={
                "access_levels": {"content": [f"@{SERVICE_LOCALPART}:{SERVER_NAME}"]}
            }
        )
        service_id, service = await self._register_localpart(
            SERVICE_LOCALPART, "pw", False
        )
        target_id, user = await self.new_user("user")
        pusher_body = {"user_id": target_id, "address": "nobody@example.com"}

        for method, path, body in CONTENT_CALLS:
            allowed = self._call(method, path, service, body)
            self.assertEqual(allowed.status_code, 200, (path, allowed.text))
            refused = self._call(method, path, user, body)
            self.assertEqual(refused.status_code, 403, (path, refused.text))

        # remove_email_pusher answers a let-in caller about the address; the
        # status depends on the account, so only the refusal is told apart.
        allowed = self._call("POST", "remove_email_pusher", service, pusher_body)
        self.assertNotIn(allowed.status_code, (401, 403), allowed.text)
        refused = self._call("POST", "remove_email_pusher", user, pusher_body)
        self.assertEqual(refused.status_code, 403, refused.text)

        # The level is not the admin right: Synapse's own admin API still
        # refuses the service account, and so does an endpoint left admin-only.
        admin_api = requests.get(
            f"{self.server_url}/_synapse/admin/v2/users/{service_id}",
            headers={"Authorization": f"Bearer {service}"},
        )
        self.assertEqual(admin_api.status_code, 403, admin_api.text)
        delete_user = self._call("POST", "delete_user", service, {"user_id": target_id})
        self.assertEqual(delete_user.status_code, 403, delete_user.text)
