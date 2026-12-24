"""The query reader the operator GETs share."""

import unittest
from types import SimpleNamespace
from typing import cast

from synapse.http.site import SynapseRequest

from synapse_pangea_chat.operator_read import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    BadRequest,
    query_arg,
    query_limit,
)


def request(**args: str) -> SynapseRequest:
    return cast(
        SynapseRequest,
        SimpleNamespace(args={k.encode(): [v.encode()] for k, v in args.items()}),
    )


class TestQueryLimit(unittest.TestCase):
    def test_accepts_one_to_the_maximum(self):
        self.assertEqual(query_limit(request()), DEFAULT_LIMIT)
        self.assertEqual(query_limit(request(limit="1")), 1)
        self.assertEqual(query_limit(request(limit=str(MAX_LIMIT))), MAX_LIMIT)

    def test_refuses_everything_else_as_the_callers_mistake(self):
        for bad in ("0", str(MAX_LIMIT + 1), "-1", "ten", "", "1.5", "\u00b2"):
            with self.subTest(limit=bad), self.assertRaises(BadRequest):
                query_limit(request(limit=bad))

    def test_an_absent_argument_is_none(self):
        self.assertIsNone(query_arg(request(), "since"))
        self.assertEqual(query_arg(request(since="s1"), "since"), "s1")


if __name__ == "__main__":
    unittest.main()
