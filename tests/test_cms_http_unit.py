"""The CMS body read (cms_http.read_body): bounded, and cancelling it closes the
connection, so a CMS that sends its headers and then stalls leaves nothing open
behind a caller's deadline."""

from __future__ import annotations

import unittest
from typing import Any
from unittest.mock import MagicMock

from synapse.http.client import BodyExceededMaxSize
from twisted.internet import defer
from twisted.python.failure import Failure
from twisted.web._newclient import TransportProxyProducer
from twisted.web.client import ResponseDone

from synapse_pangea_chat.cms_http import read_body


class _Response:
    """A response whose body protocol gets Twisted's own proxy transport, as a
    real client response's does (``loseConnection``, no ``abortConnection``)."""

    def __init__(self) -> None:
        self.connection = MagicMock(spec=["loseConnection", "stopProducing"])
        self.protocol: Any = None

    def deliverBody(self, protocol: Any) -> None:
        self.protocol = protocol
        protocol.makeConnection(TransportProxyProducer(self.connection))


class TestReadBody(unittest.TestCase):
    def _fired(self, reading: "defer.Deferred[bytes]") -> list[Any]:
        out: list[Any] = []
        reading.addBoth(out.append)
        return out

    def test_a_whole_body_is_returned(self) -> None:
        response = _Response()
        out = self._fired(read_body(response, 10))
        response.protocol.dataReceived(b"hello")
        response.protocol.connectionLost(Failure(ResponseDone()))
        self.assertEqual(out, [b"hello"])

    def test_cancelling_a_stalled_body_closes_the_connection(self) -> None:
        response = _Response()
        reading = read_body(response, 10)
        out = self._fired(reading)
        response.protocol.dataReceived(b"abc")
        reading.cancel()
        self.assertIsInstance(out[0], Failure)
        out[0].trap(defer.CancelledError)
        response.connection.loseConnection.assert_called_once_with()
        # The close then ends the body; nothing fires twice.
        response.protocol.connectionLost(Failure(ConnectionError()))
        self.assertEqual(len(out), 1)

    def test_a_body_past_the_limit_fails_and_closes_the_connection(self) -> None:
        response = _Response()
        out = self._fired(read_body(response, 4))
        response.protocol.dataReceived(b"abcdef")
        self.assertIsInstance(out[0], Failure)
        out[0].trap(BodyExceededMaxSize)
        response.connection.loseConnection.assert_called_once_with()
        response.protocol.dataReceived(b"more")
        self.assertEqual(len(out), 1)

    def test_a_lost_connection_fails_the_read(self) -> None:
        response = _Response()
        out = self._fired(read_body(response, 10))
        response.protocol.connectionLost(Failure(ConnectionError("gone")))
        out[0].trap(ConnectionError)


if __name__ == "__main__":
    unittest.main()
