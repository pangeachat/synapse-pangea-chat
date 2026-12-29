"""The CMS body read (cms_http.read_body): Synapse's bounded reader, unchanged,
except that cancelling it closes the connection, so a CMS that sends its headers
and then stalls leaves nothing open behind a caller's deadline."""

from __future__ import annotations

import unittest
from io import BytesIO
from typing import Any
from unittest.mock import MagicMock

from synapse.http.client import BodyExceededMaxSize
from twisted.internet import defer
from twisted.python.failure import Failure
from twisted.web._newclient import TransportProxyProducer
from twisted.web.client import ResponseDone
from twisted.web.http import PotentialDataLoss
from twisted.web.iweb import UNKNOWN_LENGTH

from synapse_pangea_chat.cms_http import read_body


class _Response:
    """A response whose body protocol gets Twisted's own proxy transport, as a
    real client response's does (``loseConnection``, no ``abortConnection``)."""

    def __init__(self, length: Any = UNKNOWN_LENGTH, abortable: bool = False) -> None:
        self.length = length
        self.abortable = abortable
        self.connection = MagicMock(spec=["loseConnection", "stopProducing"])
        self.protocol: Any = None

    def deliverBody(self, protocol: Any) -> None:
        self.protocol = protocol
        transport: Any = (
            MagicMock() if self.abortable else TransportProxyProducer(self.connection)
        )
        protocol.makeConnection(transport)


class TestReadBody(unittest.TestCase):
    def _read(self, response: _Response, max_bytes: int) -> tuple[Any, list[Any]]:
        stream = BytesIO()
        out: list[Any] = []
        reading = read_body(response, stream, max_bytes)
        reading.addBoth(out.append)
        return (reading, stream), out

    def test_a_whole_body_is_read(self) -> None:
        response = _Response()
        (_, stream), out = self._read(response, 10)
        response.protocol.dataReceived(b"hello")
        response.protocol.connectionLost(Failure(ResponseDone()))
        self.assertEqual(out, [5])
        self.assertEqual(stream.getvalue(), b"hello")

    def test_a_body_ended_by_the_connection_closing_is_read(self) -> None:
        # No length and no chunking: the close is the end, as Synapse reads it.
        response = _Response()
        (_, stream), out = self._read(response, 10)
        response.protocol.dataReceived(b"hello")
        response.protocol.connectionLost(Failure(PotentialDataLoss()))
        self.assertEqual(out, [5])

    def test_cancelling_a_stalled_body_closes_the_connection(self) -> None:
        response = _Response(length=100)
        (reading, _), out = self._read(response, 1000)
        response.protocol.dataReceived(b"abc")
        reading.cancel()
        out[0].trap(defer.CancelledError)
        response.connection.loseConnection.assert_called_once_with()
        # The close then ends the read; its late outcome changes nothing.
        response.protocol.connectionLost(Failure(ConnectionError()))
        self.assertEqual(len(out), 1)

    def test_a_declared_length_past_the_limit_is_refused(self) -> None:
        # Synapse's refusal aborts its transport; a proxy transport has no abort,
        # so this case is read over a transport that has one.
        response = _Response(length=100, abortable=True)
        _, out = self._read(response, 4)
        response.protocol.dataReceived(b"x")
        out[0].trap(BodyExceededMaxSize)

    def test_a_lost_connection_fails_the_read(self) -> None:
        response = _Response()
        _, out = self._read(response, 10)
        response.protocol.connectionLost(Failure(ConnectionError("gone")))
        out[0].trap(ConnectionError)


if __name__ == "__main__":
    unittest.main()
