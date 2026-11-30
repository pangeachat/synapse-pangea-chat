"""Whose control a Protected refusal names, for the caller of a module
endpoint that changed a membership for someone (``org.pangea.control_by``)."""

from __future__ import annotations

import unittest

from synapse.api.errors import Codes, SynapseError

from synapse_pangea_chat.protected_refusal import control_by, mark_parties

ADMIN, STUDENT, TEAM = "@admin:x", "@student:x", "@team:x"


def _refusal(by: str) -> SynapseError:
    return SynapseError(
        403,
        "Invites have been disabled on this server",
        Codes.FORBIDDEN,
        additional_fields={
            "org.pangea.control": "outside.other_courses",
            "org.pangea.control_by": by,
        },
    )


class TestControlBy(unittest.TestCase):
    def test_the_sender_hears_what_the_refusal_says(self) -> None:
        for by in ("you", "them"):
            error = _refusal(by)
            mark_parties(error, STUDENT, STUDENT)
            self.assertEqual(control_by(error, STUDENT), by)

    def test_the_target_of_an_invite_hears_the_other_side(self) -> None:
        # An admin invites the student for their class code: the student's
        # own course refused ("them" to the admin) is "you" to the student.
        error = _refusal("them")
        mark_parties(error, ADMIN, STUDENT)
        self.assertEqual(control_by(error, STUDENT), "you")
        error = _refusal("you")
        mark_parties(error, ADMIN, STUDENT)
        self.assertEqual(control_by(error, STUDENT), "them")

    def test_a_caller_who_is_neither_party_hears_them(self) -> None:
        error = _refusal("them")
        mark_parties(error, ADMIN, STUDENT)
        self.assertEqual(control_by(error, TEAM), "them")

    def test_an_unmarked_refusal_is_read_as_it_says(self) -> None:
        self.assertEqual(control_by(_refusal("them"), STUDENT), "them")

    def test_only_a_protected_refusal_is_marked(self) -> None:
        error = SynapseError(403, "Forbidden", Codes.FORBIDDEN)
        mark_parties(error, ADMIN, STUDENT)
        self.assertFalse(hasattr(error, "pangea_parties"))


if __name__ == "__main__":
    unittest.main()
