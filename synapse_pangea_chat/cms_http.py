"""One way to call the Payload CMS from the module: the service-users API key,
a bounded body, and an optional timeout. Callers keep their own error types
and decide what a status code means."""

from __future__ import annotations

import json
from io import BytesIO
from typing import Any, Dict, Optional, Tuple

from synapse.http.client import BodyExceededMaxSize
from synapse.logging.context import make_deferred_yieldable
from twisted.internet import defer, protocol
from twisted.python.failure import Failure
from twisted.web.client import ResponseDone
from twisted.web.http_headers import Headers

SERVICE_USERS_COLLECTION = "service-users"


def service_headers(api_key: str, *, json_body: bool = False) -> Headers:
    headers: Dict[str, Any] = {
        "Authorization": [f"{SERVICE_USERS_COLLECTION} API-Key {api_key}"]
    }
    if json_body:
        headers["Content-Type"] = ["application/json"]
    return Headers(headers)


def canonical_activity_where(activity_id: str) -> Dict[str, str]:
    """The where clause for an activity's canonical ``activities-v2`` row:
    its id, and not one of its localized variants."""
    return {
        "where[res.plan.activity_id][equals]": activity_id,
        "where[req.source_request_hash][exists]": "false",
    }


async def cms_request(
    http_client: Any,
    method: str,
    url: str,
    headers: Headers,
    *,
    max_bytes: int,
    body: Optional[Dict[str, Any]] = None,
    timeout_seconds: Optional[float] = None,
    reactor: Any = None,
) -> Tuple[int, bytes]:
    """The response's status and raw body, read up to ``max_bytes``. With a
    timeout, reading the body is bounded by it (``reactor`` required)."""
    if body is None:
        response = await http_client.request(method, url, headers=headers)
    else:
        response = await http_client.request(
            method, url, data=json.dumps(body).encode(), headers=headers
        )
    reading = read_body(response, max_bytes)
    if timeout_seconds is not None:
        reading = reading.addTimeout(timeout_seconds, reactor)
    raw = await make_deferred_yieldable(reading)
    return response.code, raw


def _close(transport: Any) -> None:
    """Close the response's connection. A body reader's transport is Twisted's
    proxy for the connection, which offers ``loseConnection`` and not
    ``abortConnection``; a plain transport is aborted."""
    if transport is None:
        return
    abort = getattr(transport, "abortConnection", None)
    if abort is not None:
        abort()
    else:
        transport.loseConnection()


def read_body(response: Any, max_bytes: int) -> "defer.Deferred[bytes]":
    """A Deferred of the response body, failing with ``BodyExceededMaxSize`` past
    ``max_bytes``. Cancelling it (a caller's timeout) closes the connection, so
    a CMS that sends its headers and then stalls leaves nothing open behind the
    deadline; Synapse's ``read_body_with_max_size`` has no canceller."""

    class _Body(protocol.Protocol):
        def __init__(self) -> None:
            self.buffer = BytesIO()
            self.length = 0

        def dataReceived(self, data: bytes) -> None:
            if result.called:
                return
            self.length += len(data)
            if self.length > max_bytes:
                result.errback(BodyExceededMaxSize())
                _close(self.transport)
                return
            self.buffer.write(data)

        def connectionLost(self, reason: Failure = protocol.connectionDone) -> None:
            if result.called:
                return
            if reason.check(ResponseDone):
                result.callback(self.buffer.getvalue())
            else:
                result.errback(reason)

    body = _Body()
    result: "defer.Deferred[bytes]" = defer.Deferred(lambda _: _close(body.transport))
    response.deliverBody(body)
    return result
