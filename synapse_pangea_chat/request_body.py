"""Reading the JSON body of a request to one of the module's endpoints.

A body that cannot be read is the caller's mistake: each function returns None
and the endpoint answers 400. Synapse's Sentry setup turns every ERROR log into
an event, so none of them logs above INFO.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from synapse.http.site import SynapseRequest

logger = logging.getLogger("synapse.module.synapse_pangea_chat.request_body")


async def extract_body_json(request: SynapseRequest) -> Any:
    """The body of a request sent as ``application/json``."""
    if not _is_sent_as_json(request) or request.content is None:
        return None
    try:
        return json.loads(request.content.read().decode("utf-8"))
    # silent-ok: malformed body - the caller answers 400 (logged at INFO)
    except Exception as e:
        logger.info("Request body is not valid JSON: %s", type(e).__name__)
        return None


def read_json(request: SynapseRequest, max_bytes: Optional[int] = None) -> Any:
    """The body whatever its content type, refused over ``max_bytes``. Never
    logs: these bodies carry addresses and a reporter's reason."""
    try:
        if max_bytes is None:
            raw = request.content.read()
        else:
            raw = request.content.read(max_bytes + 1)
            if len(raw) > max_bytes:
                return None
        return json.loads(raw.decode("utf-8"))
    # silent-ok: an unreadable body is answered 400, and must not reach a log
    except Exception:
        return None


def read_json_object(request: SynapseRequest) -> Optional[Dict[str, Any]]:
    """The body as an object, with an empty body read as an empty object."""
    try:
        content = request.content.read()
        parsed = json.loads(content) if content else {}
    # silent-ok: malformed body - the caller answers 400
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _is_sent_as_json(request: SynapseRequest) -> bool:
    content_type = request.getHeader("Content-Type")
    return content_type is not None and content_type.lower().strip().startswith(
        "application/json"
    )
