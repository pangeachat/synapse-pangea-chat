"""One way to call the Payload CMS from the module: the service-users API key,
a bounded body, and an optional timeout. Callers keep their own error types
and decide what a status code means. `direct_push` calls Sygnal through it too."""

from __future__ import annotations

import json
from io import BytesIO
from typing import Any, Dict, Optional, Tuple, cast

from synapse.http.client import read_body_with_max_size
from synapse.logging.context import make_deferred_yieldable
from twisted.internet import defer
from twisted.python.failure import Failure
from twisted.web.http_headers import Headers
from twisted.web.iweb import IResponse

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
    buffer = BytesIO()
    reading = read_body(response, buffer, max_bytes)
    if timeout_seconds is not None:
        reading = reading.addTimeout(timeout_seconds, reactor)
    await make_deferred_yieldable(reading)
    return response.code, buffer.getvalue()


class _Delivered:
    """The response, noting the protocol its body is delivered to, so the
    connection can be closed through that protocol's transport."""

    def __init__(self, response: Any) -> None:
        self._response = response
        self.protocol: Any = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)

    def deliverBody(self, protocol: Any) -> None:
        self.protocol = protocol
        self._response.deliverBody(protocol)


def read_body(response: Any, stream: Any, max_bytes: int) -> "defer.Deferred[int]":
    """Synapse's ``read_body_with_max_size``, unchanged, with a canceller: cancelling
    it (a caller's timeout) closes the connection, so a CMS that sends its headers
    and then stalls leaves nothing open behind the deadline. Synapse's reader has
    no canceller, so a timeout over it stops the wait and keeps the connection."""
    delivered = _Delivered(response)
    reading = read_body_with_max_size(cast(IResponse, delivered), stream, max_bytes)

    def close(_: Any) -> None:
        # A body protocol's transport is Twisted's proxy for the connection, which
        # offers ``loseConnection`` and not ``abortConnection``.
        transport = getattr(delivered.protocol, "transport", None)
        if transport is not None:
            transport.loseConnection()

    result: "defer.Deferred[int]" = defer.Deferred(close)

    def forward(outcome: Any) -> None:
        # After a cancel the read still ends (the close ends it); that late
        # outcome has nowhere to go and is dropped here, not raised.
        if result.called:
            return
        if isinstance(outcome, Failure):
            result.errback(outcome)
        else:
            result.callback(outcome)

    reading.addBoth(forward)
    return result
