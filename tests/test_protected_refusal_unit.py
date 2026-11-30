"""Whose control a Protected refusal names (``org.pangea.control_by``):
judged for the requester, the change's own sender unless the module, making
the change for someone, names them with ``acting_for``."""

from __future__ import annotations

import unittest

from synapse.api.errors import Codes, SynapseError

from synapse_pangea_chat.protected_refusal import acting_for, control_by, requester
from synapse_pangea_chat.student_invitations.controls import (
    by_requester,
    refused_for,
)

ADMIN, STUDENT, TEAM = "@admin:x", "@student:x", "@team:x"


def _by(answer: object) -> str:
    assert isinstance(answer, tuple)
    return str(answer[1]["org.pangea.control_by"])


class TestRequester(unittest.TestCase):
    def test_without_acting_for_the_sender_is_the_requester(self) -> None:
        self.assertIsNone(requester())
        self.assertEqual(by_requester([ADMIN, STUDENT]), ([ADMIN, STUDENT], ADMIN))
        self.assertEqual(_by(refused_for("outside.dms", ADMIN)), "you")

    def test_acting_for_puts_the_requester_first(self) -> None:
        # An admin invites the student for their class code: the student's
        # controls are judged first and their refusal is "you".
        with acting_for(STUDENT):
            self.assertEqual(
                by_requester([ADMIN, STUDENT]), ([STUDENT, ADMIN], STUDENT)
            )
            self.assertEqual(_by(refused_for("outside.dms", STUDENT)), "you")
            self.assertEqual(_by(refused_for("outside.dms", ADMIN)), "them")
        self.assertIsNone(requester())

    def test_a_requester_who_is_no_party_hears_them(self) -> None:
        with acting_for(TEAM):
            ordered, asked = by_requester([ADMIN, STUDENT])
            self.assertEqual((ordered, asked), ([ADMIN, STUDENT], TEAM))
            self.assertEqual(_by(refused_for("outside.dms", STUDENT)), "them")

    def test_an_endpoint_reads_what_the_refusal_said(self) -> None:
        for by in ("you", "them"):
            error = SynapseError(
                403,
                "Not allowed to join this room",
                Codes.FORBIDDEN,
                additional_fields={
                    "org.pangea.control": "outside.other_courses",
                    "org.pangea.control_by": by,
                },
            )
            self.assertEqual(control_by(error), by)


if __name__ == "__main__":
    unittest.main()
