"""A signed-in person reads and lifts what they refused as a CMS contact,
against a real Synapse and a stand-in CMS."""

import requests

from .base_e2e import BaseSynapseE2ETest
from .mock_cms_server import MockCmsServer
from .test_notice_delivery_e2e import MODULE_CONFIG

MODULE_KEY = "e2e-module-cms-key"
PATH = "/_synapse/client/pangea/v1/contact_preferences"
NOTHING = {"refused": [], "all_off": False, "suppressed": False, "disabled": False}


class _Preferences(BaseSynapseE2ETest):
    def _read(self, token):
        return requests.get(
            f"{self.server_url}{PATH}", headers={"Authorization": f"Bearer {token}"}
        )

    def _clear(self, token, body):
        return requests.post(
            f"{self.server_url}{PATH}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
        )

    async def _account(self, admin_token, name, *addresses):
        user_id, token = await self.new_user(name)
        response = requests.put(
            f"{self.server_url}/_synapse/admin/v2/users/{user_id}",
            json={"threepids": [{"medium": "email", "address": a} for a in addresses]},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return token

    def _address(self, name):
        return f"{self.localpart(name)}@example.test"


class TestContactPreferencesE2E(_Preferences):
    cms: MockCmsServer
    cms_url: str

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.cms = MockCmsServer()
        cls.cms_url = cls.cms.start()
        cls.addClassCleanup(cls.cms.stop)

    def setUp(self) -> None:
        super().setUp()
        self.cms.set_refusal_status(200)

    async def _admin(self):
        await self.homeserver(
            module_config={
                **MODULE_CONFIG,
                "cms_base_url": self.cms_url,
                "cms_service_api_key": MODULE_KEY,
            }
        )
        _, admin_token = await self.new_user("admin", admin=True)
        return admin_token

    async def test_reads_what_a_contact_at_any_confirmed_address_refused(self):
        admin = await self._admin()
        first, second = self._address("first"), self._address("second")
        token = await self._account(admin, "alice", first, second)
        self.cms.set_contact_refusal(first, {"campaigns"}, suppressed=True)
        self.cms.set_contact_refusal(second, {"suggestions"}, all_off=True)

        response = self._read(token)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                "refused": ["campaigns", "suggestions"],
                "all_off": True,
                "suppressed": True,
                "disabled": False,
            },
        )
        authorization, body = self.cms.refusal_asks[-1]
        self.assertEqual(authorization, f"service-users API-Key {MODULE_KEY}")
        self.assertEqual(sorted(body["emails"]), sorted([first, second]))

    async def test_another_accounts_contact_is_neither_read_nor_cleared(self):
        admin = await self._admin()
        mine, theirs = self._address("mine"), self._address("theirs")
        token = await self._account(admin, "bob", mine)
        await self._account(admin, "carol", theirs)
        self.cms.set_contact_refusal(theirs, {"campaigns"}, all_off=True)

        self.assertEqual(self._read(token).json(), NOTHING)
        for body in ({"category": "campaigns"}, {"all_off": True}):
            cleared = self._clear(token, body)
            self.assertEqual(cleared.status_code, 200, cleared.text)
            self.assertEqual(cleared.json(), {"cleared": False, **NOTHING})
        # An address in the body is ignored: the account's own are read here.
        self._clear(token, {"category": "campaigns", "emails": [theirs]})
        self.assertEqual(self.cms.contact_refusal(theirs)["categories"], {"campaigns"})
        self.assertTrue(self.cms.contact_refusal(theirs)["all_off"])

    async def test_clears_one_kind_then_the_all_mail_switch(self):
        admin = await self._admin()
        address = self._address("clear")
        token = await self._account(admin, "dave", address)
        self.cms.set_contact_refusal(
            address, {"campaigns", "suggestions"}, all_off=True, suppressed=True
        )

        one = self._clear(token, {"category": "campaigns"})
        self.assertEqual(one.status_code, 200, one.text)
        self.assertEqual(
            one.json(),
            {
                "cleared": True,
                "refused": ["suggestions"],
                "all_off": True,
                "suppressed": True,
                "disabled": False,
            },
        )
        switch = self._clear(token, {"all_off": True}).json()
        self.assertTrue(switch["cleared"])
        self.assertFalse(switch["all_off"])
        # The suppression is the team's to lift; no call here removes it.
        self.assertTrue(switch["suppressed"])
        self.assertTrue(self.cms.contact_refusal(address)["suppressed"])
        self.assertTrue(
            any(
                "contact refusal cleared from the app" in line
                and "refusal=campaigns" in line
                for line in self.server_log()
            )
        )

    async def test_an_account_without_a_confirmed_address_is_not_asked(self):
        await self._admin()
        _, token = await self.new_user("noaddress")
        asks = len(self.cms.refusal_asks)
        self.assertEqual(self._read(token).json(), NOTHING)
        self.assertEqual(
            self._clear(token, {"all_off": True}).json(), {"cleared": False, **NOTHING}
        )
        self.assertEqual(len(self.cms.refusal_asks), asks)

    async def test_a_bad_body_is_400_and_no_token_is_401(self):
        admin = await self._admin()
        token = await self._account(admin, "erin", self._address("bad"))
        for body in (
            {},
            {"category": "missed_message"},
            {"category": "campaigns", "all_off": True},
        ):
            self.assertEqual(self._clear(token, body).status_code, 400, body)
        self.assertEqual(requests.get(f"{self.server_url}{PATH}").status_code, 401)
        self.assertEqual(
            requests.post(
                f"{self.server_url}{PATH}", json={"all_off": True}
            ).status_code,
            401,
        )

    async def test_a_burst_from_one_account_is_limited_and_others_are_not(self):
        admin = await self._admin()
        token = await self._account(admin, "gina", self._address("burst"))
        other = await self._account(admin, "hank", self._address("calm"))
        statuses = [self._read(token).status_code for _ in range(31)]
        self.assertEqual(statuses[:30], [200] * 30)
        self.assertEqual(statuses[30], 429)
        self.assertEqual(self._read(other).status_code, 200)

    async def test_a_failing_cms_is_502_never_an_empty_state(self):
        admin = await self._admin()
        token = await self._account(admin, "frank", self._address("failing"))
        self.cms.set_refusal_status(503)
        for response in (self._read(token), self._clear(token, {"all_off": True})):
            self.assertEqual(response.status_code, 502, response.text)
            self.assertNotIn("refused", response.json())
