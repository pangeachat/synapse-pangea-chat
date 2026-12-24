"""Reading the query of an operator's paged GET (quest_courses, activity_usage)."""

from __future__ import annotations

from typing import Dict, Optional

from synapse.http.site import SynapseRequest

DEFAULT_LIMIT = 200
MAX_LIMIT = 1000


class BadRequest(Exception):
    """The caller's query is malformed: answered 400 with the reason."""


class WrongServer(Exception):
    """The caller's cursor came from another server: answered 409."""


def query_arg(request: SynapseRequest, name: str) -> Optional[str]:
    args: Dict[bytes, list] = dict(request.args or {})
    values = args.get(name.encode())
    if not values:
        return None
    return values[0].decode("utf-8", "replace")


def query_limit(request: SynapseRequest) -> int:
    raw = query_arg(request, "limit")
    if raw is None:
        return DEFAULT_LIMIT
    # isdigit alone accepts characters int() refuses, such as a superscript two.
    if not (raw.isascii() and raw.isdigit()) or not 1 <= int(raw) <= MAX_LIMIT:
        raise BadRequest(f"limit must be an integer from 1 to {MAX_LIMIT}")
    return int(raw)
