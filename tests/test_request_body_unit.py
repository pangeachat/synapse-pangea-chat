"""The readers every endpoint takes its JSON body through."""

import logging
import unittest
from io import BytesIO
from types import SimpleNamespace
from typing import Optional, cast

from synapse.http.site import SynapseRequest

from synapse_pangea_chat.request_body import (
    extract_body_json,
    read_json,
    read_json_object,
)

LOGGER = "synapse.module.synapse_pangea_chat.request_body"
MALFORMED = (b"{", b"", b"\xff", b"{'okapi': 1}")


def request(
    body: bytes, content_type: Optional[str] = "application/json"
) -> SynapseRequest:
    return cast(
        SynapseRequest,
        SimpleNamespace(content=BytesIO(body), getHeader=lambda _: content_type),
    )


class TestExtractBodyJson(unittest.IsolatedAsyncioTestCase):
    async def test_a_malformed_body_is_not_a_sentry_event(self):
        # Synapse's Sentry setup turns every ERROR log into an event.
        for body in MALFORMED:
            with self.subTest(body=body), self.assertLogs(LOGGER, "INFO") as logs:
                self.assertIsNone(await extract_body_json(request(body)))
            self.assertEqual([r.levelno for r in logs.records], [logging.INFO])
            self.assertNotIn("okapi", logs.output[0])

    async def test_reads_only_a_body_sent_as_json(self):
        body = b'{"a": 1}'
        self.assertEqual(
            await extract_body_json(request(body, "Application/JSON; charset=utf-8")),
            {"a": 1},
        )
        for content_type in (None, "text/plain"):
            self.assertIsNone(await extract_body_json(request(body, content_type)))


class TestReadJson(unittest.TestCase):
    def test_reads_whatever_the_content_type(self):
        self.assertEqual(read_json(request(b"[1]", None)), [1])

    def test_a_body_over_the_limit_is_refused(self):
        self.assertEqual(read_json(request(b"[1]"), max_bytes=3), [1])
        self.assertIsNone(read_json(request(b"[12]"), max_bytes=3))

    def test_a_malformed_body_is_never_logged(self):
        for body in MALFORMED:
            with self.subTest(body=body), self.assertNoLogs(level="DEBUG"):
                self.assertIsNone(read_json(request(body)))


class TestReadJsonObject(unittest.TestCase):
    def test_an_empty_body_is_an_empty_object(self):
        self.assertEqual(read_json_object(request(b"")), {})

    def test_refuses_anything_but_an_object(self):
        self.assertEqual(read_json_object(request(b'{"a": 1}')), {"a": 1})
        for body in (b"[]", b"1", b"null", b"{", b"\xff"):
            with self.subTest(body=body):
                self.assertIsNone(read_json_object(request(body)))


if __name__ == "__main__":
    unittest.main()
