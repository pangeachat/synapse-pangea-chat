"""Explicit Sentry capture for module code.

Background tasks, module callbacks and ``respond_with_json`` handlers never
reach Synapse's request-level Sentry capture, so a failure they absorb is
invisible unless it is captured here (issue #197).
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, Mapping, Optional

try:
    import sentry_sdk  # type: ignore[import-not-found]
# silent-ok: sentry-sdk is an optional Synapse extra; without it captures are no-ops
except ImportError:  # pragma: no cover - sentry is optional at runtime
    sentry_sdk = None


def capture_exception(e: BaseException) -> None:
    if sentry_sdk is not None:
        sentry_sdk.capture_exception(e)


def capture_message(
    message: str,
    *,
    level: str,
    tags: Optional[Mapping[str, str]] = None,
    context: Optional[Mapping[str, Any]] = None,
) -> None:
    """A Sentry event for an unexpected state that raised nothing. The
    message is fixed text, so events group by it; ``tags`` and ``context``
    carry the ids and counts. Never pass personal data: no addresses, user
    ids or free text a person wrote."""
    if sentry_sdk is not None:
        sentry_sdk.capture_message(
            message,
            level=level,
            tags=dict(tags or {}),
            contexts={"pangea": dict(context or {})},
        )


#: When each throttled reason was last sent, by this process.
_last_sent: Dict[str, float] = {}


def capture_throttled(
    reason: str,
    message: str,
    *,
    level: str,
    every_seconds: float,
    tags: Optional[Mapping[str, str]] = None,
    context: Optional[Mapping[str, Any]] = None,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """:func:`capture_message`, at most once per ``every_seconds`` for one
    ``reason``, for a failure that can repeat every few seconds while it lasts
    (a delivery loop, a busy room). ``reason`` is a stable code; it is added as
    the ``reason`` tag and keys the throttle. True when it was sent."""
    now = clock()
    last = _last_sent.get(reason)
    if last is not None and now - last < every_seconds:
        return False
    _last_sent[reason] = now
    capture_message(
        message,
        level=level,
        tags={**dict(tags or {}), "reason": reason},
        context=context,
    )
    return True


def reset_throttle() -> None:
    """Test seam: forget what was sent."""
    _last_sent.clear()
