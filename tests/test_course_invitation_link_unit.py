"""The course's one claim link: kept on its invitation, read by an administrator,
carried by every email, gone at the claim or a revoke
(create-course-space.instructions.md, "Managing an invitation")."""

import unittest
from unittest.mock import AsyncMock, MagicMock

from synapse.api.errors import SynapseError

from synapse_pangea_chat.email_invite.course_claims import CourseClaimStore
from synapse_pangea_chat.email_invite.course_invitation_api import CourseInvitationAPI
from tests.moderation_doubles import DbPoolDouble

SPEC = {"title": "Course", "course_plan_id": "quest", "target_language": "es"}


class TestCourseLink(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hs = MagicMock()
        self.hs.get_clock.return_value.time_msec.return_value = 5
        self.pool = DbPoolDouble()
        self.hs.get_datastores.return_value.main.db_pool = self.pool
        self.claims = CourseClaimStore(self.hs)
        await self.claims._ensure_table()
        self.store = self.claims.invitations
        self.ident, _ = await self.store.prepare(
            "@operator:x", "request-1", SPEC, "teacher@school.example", "abc2def", 1
        )
        api = MagicMock()
        api._hs = self.hs
        self.mailer = MagicMock()
        self.mailer.send_course_reminder = AsyncMock()
        self.resource = CourseInvitationAPI(
            api,
            MagicMock(app_base_url="https://app.example.test/"),
            self.claims,
            self.store,
            self.mailer,
            "status",
            self.ident,
            contact_refusals=MagicMock(refusal=AsyncMock(return_value=None)),
        )
        self.resource._contact_refusal = AsyncMock(return_value=None)
        self.resource.code = AsyncMock(return_value="new3cde")

    def _url(self, code):
        return f"https://app.example.test/{code}?cinv={self.ident}"

    def _forget_the_link(self):
        """An invitation prepared before links were kept: fingerprints only."""
        self.pool.connection.execute(
            "UPDATE pangea_course_invitation SET claim_code = NULL"
        )

    async def test_the_link_is_the_one_the_invitation_was_prepared_with(self):
        first = await self.resource.link()
        self.assertEqual(
            first,
            {
                "invitation_id": self.ident,
                "claim_url": self._url("abc2def"),
            },
        )
        self.assertEqual(await self.resource.link(), first)
        self.resource.code.assert_not_awaited()

    async def test_every_email_carries_the_same_link(self):
        await self.resource.send(
            self.ident,
            await self.resource.link_code(self.ident),
            "t@x.org",
            rendered={},
        )
        await self.resource.send(
            self.ident,
            await self.resource.link_code(self.ident),
            "t@x.org",
            rendered={},
        )
        urls = {
            call.kwargs["claim_url"]
            for call in self.mailer.send_course_reminder.await_args_list
        }
        self.assertEqual(urls, {self._url("abc2def")})

    async def test_an_older_invitation_gets_its_link_at_first_need_and_keeps_it(self):
        self._forget_the_link()
        first = await self.resource.link()
        self.assertEqual(first["claim_url"], self._url("new3cde"))
        self.resource.code = AsyncMock(return_value="zzz9zzz")
        self.assertEqual(await self.resource.link(), first)
        # The link claims, and so does the one already emailed.
        for code in ("new3cde", "abc2def"):
            found = await self.store.for_code(code)
            self.assertEqual(found["invitation_id"], self.ident)
        self.assertIsNone(await self.store.for_code("zzz9zzz"))

    async def test_two_first_reads_at_once_settle_on_one_link(self):
        self._forget_the_link()
        self.assertEqual(
            await self.store.keep_claim_code(self.ident, "one1one"), "one1one"
        )
        self.assertEqual(
            await self.store.keep_claim_code(self.ident, "two2two"), "one1one"
        )
        self.assertIsNone(await self.store.for_code("two2two"))

    async def test_a_code_another_invitation_holds_is_not_taken(self):
        other, _ = await self.store.prepare(
            "@operator:x", "request-2", SPEC, "other@school.example", "oth3rcd", 1
        )
        self._forget_the_link()
        with self.assertRaises(SynapseError) as error:
            await self.store.keep_claim_code(self.ident, "oth3rcd")
        self.assertEqual(error.exception.code, 503)
        self.assertEqual((await self.store.for_code("oth3rcd"))["invitation_id"], other)

    async def test_no_link_once_claimed_revoked_or_mid_claim(self):
        await self.store.reserve_creation(self.ident, "@teacher:x")
        with self.assertRaises(SynapseError) as error:
            await self.resource.link()
        self.assertEqual(error.exception.code, 409)
        await self.store.associate(self.ident, "@teacher:x", "!room:x")
        await self.store.complete(self.ident, "@teacher:x", "!room:x", 4)
        with self.assertRaises(SynapseError) as error:
            await self.resource.link()
        self.assertEqual(error.exception.code, 409)
        self.assertEqual(self._stored_codes(), [None])

    async def test_a_revoke_forgets_the_link(self):
        await self.store.revoke(self.ident)
        self.assertEqual(self._stored_codes(), [None])
        with self.assertRaises(SynapseError) as error:
            await self.resource.link()
        self.assertEqual(error.exception.code, 409)

    async def test_an_unknown_invitation_and_a_room_reference_have_no_link(self):
        self.resource.invitation_id = "nope"
        with self.assertRaises(SynapseError) as error:
            await self.resource.link()
        self.assertEqual(error.exception.code, 404)
        self.resource.invitation_id = "!room:x"
        with self.assertRaises(SynapseError) as error:
            await self.resource.link()
        self.assertEqual(error.exception.code, 400)

    async def test_status_and_rows_never_carry_the_link(self):
        await self.resource.link()
        self.assertNotIn("abc2def", str(await self.store.status(self.ident)))
        self.assertNotIn("abc2def", str(await self.store.get(self.ident)))

    async def test_reading_the_link_logs_no_code(self):
        with self.assertLogs(
            "synapse.module.synapse_pangea_chat.email_invite", level="INFO"
        ) as logs:
            await self.resource.link(operator="@operator:x")
        self.assertNotIn("abc2def", "\n".join(logs.output))
        self.assertIn(self.ident, "\n".join(logs.output))

    def _stored_codes(self):
        return [
            row[0]
            for row in self.pool.connection.execute(
                "SELECT claim_code FROM pangea_course_invitation"
            )
        ]
