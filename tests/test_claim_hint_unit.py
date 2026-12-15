"""What a claim link shows a signed-out educator: the course's name and the
address it was requested from, read with both halves of the link and only while
the course can still be claimed (create-course-space.instructions.md, "What the
educator sees")."""

import io
import json
import unittest
from unittest.mock import MagicMock
from uuid import uuid4

from synapse_pangea_chat.email_invite.claim_hint import (
    claim_hint,
    register_claim_hint,
)
from synapse_pangea_chat.email_invite.course_claims import CourseClaimStore
from synapse_pangea_chat.student_invitations.rate_limits import parse_rate_limits
from tests.moderation_doubles import DbPoolDouble

SPEC = {"title": "Spanish 1", "course_plan_id": "quest", "target_language": "es"}
EMAIL = "Ana@School.example"
CODE = "abc2def"
TEACHER = "@ana:x"


class TestClaimHint(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        hs = MagicMock()
        hs.get_datastores.return_value.main.db_pool = DbPoolDouble()
        claims = CourseClaimStore(hs)
        await claims._ensure_table()
        self.store = claims.invitations
        self.ident = await self.prepare()

    async def prepare(self, key="request-1", code=CODE, spec=SPEC, **kwargs):
        ident, _ = await self.store.prepare(
            "@operator:x", key, spec, EMAIL, code, 1, **kwargs
        )
        return ident

    async def hint(self, ident, code=CODE):
        return await claim_hint(
            self.store, {"invitation_id": ident, "access_code": code}
        )

    async def assert_hidden(self, ident, code=CODE):
        status, body = await self.hint(ident, code)
        self.assertEqual(status, 404)
        self.assertNotIn("school", str(body).lower())

    async def test_a_waiting_course_shows_its_name_and_requested_address(self):
        self.assertEqual(
            await self.hint(self.ident),
            # The form Synapse stores a verified address in, as the student hint's.
            (200, {"course_name": "Spanish 1", "invited_email": "ana@school.example"}),
        )

    async def test_the_code_matches_however_it_is_cased(self):
        status, _ = await self.hint(self.ident, CODE.upper())
        self.assertEqual(status, 200)

    async def test_a_co_teacher_invitation_shows_its_course(self):
        ident = await self.prepare(
            "invite-1",
            "n3wcd31",
            {**SPEC, "kind": "instructor", "title": "Spanish 2"},
            room_id="!course:x",
        )
        status, body = await self.hint(ident, "n3wcd31")
        self.assertEqual((status, body["course_name"]), (200, "Spanish 2"))

    async def test_both_halves_of_one_link_are_needed(self):
        other = await self.prepare("request-2", "oth3rcd")
        await self.assert_hidden(self.ident, "wr0ngcd")
        await self.assert_hidden(str(uuid4()))
        await self.assert_hidden(self.ident, "oth3rcd")
        await self.assert_hidden(other)

    async def test_a_request_without_both_halves_shows_nothing(self):
        for body in (
            None,
            [],
            {},
            {"invitation_id": self.ident},
            {"access_code": CODE},
            {"invitation_id": self.ident, "access_code": 7},
            {"invitation_id": self.ident, "access_code": "\ud800"},
            {"invitation_id": [self.ident], "access_code": CODE},
            {"invitation_id": "\x00", "access_code": CODE},
        ):
            with self.subTest(body=body):
                status, _ = await claim_hint(self.store, body)
                self.assertEqual(status, 404)

    async def test_nothing_shows_once_a_claim_starts_or_completes(self):
        await self.store.reserve_creation(self.ident, TEACHER)
        await self.assert_hidden(self.ident)
        await self.store.associate(self.ident, TEACHER, "!room:x")
        await self.store.complete(self.ident, TEACHER, "!room:x", 4)
        await self.assert_hidden(self.ident)

    async def test_nothing_shows_once_revoked(self):
        await self.store.revoke(self.ident)
        await self.assert_hidden(self.ident)

    async def test_redirected_mail_leaves_the_requested_address_out(self):
        await self.store.set_delivery_address(self.ident, "ana@home.example")
        self.assertEqual(
            await self.hint(self.ident),
            (200, {"course_name": "Spanish 1", "invited_email": None}),
        )

    async def test_mail_sent_to_the_requested_address_still_shows_it(self):
        await self.store.set_delivery_address(self.ident, "ana@school.example")
        _, body = await self.hint(self.ident)
        self.assertEqual(body["invited_email"], "ana@school.example")

    async def test_the_route_is_limited_per_client_address(self):
        limits = parse_rate_limits({"course_invitations_hint_requests_per_burst": 2})
        api = MagicMock()
        register_claim_hint(
            api, MagicMock(student_invitation_rate_limits=limits), self.store
        )
        route = api.register_web_resource.call_args.kwargs["resource"]
        link = json.dumps({"invitation_id": self.ident, "access_code": CODE}).encode()

        async def ask(address):
            request = MagicMock(content=io.BytesIO(link))
            request.getClientAddress.return_value.host = address
            return (await route._dispatch(request))[0]

        self.assertEqual([await ask("192.0.2.1") for _ in range(3)], [200, 200, 429])
        self.assertEqual(await ask("192.0.2.2"), 200)


if __name__ == "__main__":
    unittest.main()
