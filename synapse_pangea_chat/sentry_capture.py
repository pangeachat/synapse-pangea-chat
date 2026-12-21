"""Explicit Sentry capture for module code.

Background tasks, module callbacks and ``respond_with_json`` handlers never
reach Synapse's request-level Sentry capture, so a failure they absorb is
invisible unless it is captured here (issue #197).

Synapse starts Sentry with the SDK's default logging integration, which makes
a Sentry event of every log record at ERROR or above. So a failure captured
explicitly is logged at WARNING (``exc_info=True`` keeps a traceback), or it
reaches Sentry twice, the second time grouped by the log's format string.
``tests/test_sentry_single_report_unit.py`` holds every module to this.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, Mapping, Optional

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
    without_breadcrumbs: bool = False,
) -> None:
    """A Sentry event for an unexpected state that raised nothing. The
    message is fixed text, so events group by it; ``tags`` and ``context``
    carry the ids and counts. Never pass personal data: no addresses, user
    ids or free text a person wrote.

    ``without_breadcrumbs`` sends the event with only these arguments: none of
    the breadcrumbs the logging integration collected (the log lines just
    before it name rooms, events and incidents) and no attached stack (its
    frames carry local values). For a report that must carry no ids."""
    if sentry_sdk is None:
        return
    if not without_breadcrumbs:
        sentry_sdk.capture_message(
            message,
            level=level,
            tags=dict(tags or {}),
            contexts={"pangea": dict(context or {})},
        )
        return
    with _scope_without_breadcrumbs() as scope:
        for key, value in dict(tags or {}).items():
            scope.set_tag(key, value)
        scope.set_context("pangea", dict(context or {}))
        # An empty "threads" stops the SDK attaching the current stack, whose
        # frames carry the callers' local values (attach_stacktrace).
        sentry_sdk.capture_event(
            {"message": message, "level": level, "threads": {"values": []}}
        )


def _bare(event: Dict[str, Any], _hint: Any) -> Dict[str, Any]:
    """Drop the breadcrumbs (the log lines before the report) whatever scope
    they were merged from."""
    event["breadcrumbs"] = {"values": []}
    return event


@contextmanager
def _scope_without_breadcrumbs() -> Iterator[Any]:
    """A forked scope whose event carries only the report's own arguments. In
    SDK 2.x and later an event merges the isolation scope's breadcrumbs (where
    the logging integration puts them) with the current scope's, so both are
    forked and cleared, and an event processor empties whatever is merged
    anyway; the originals are untouched. SDK 1.x has one scope stack."""
    if hasattr(sentry_sdk, "isolation_scope"):
        with sentry_sdk.isolation_scope() as isolation, sentry_sdk.new_scope() as scope:
            isolation.clear_breadcrumbs()
            scope.clear_breadcrumbs()
            scope.add_event_processor(_bare)
            yield scope
    else:  # pragma: no cover - sentry-sdk 1.x
        with sentry_sdk.push_scope() as scope:
            scope.clear_breadcrumbs()
            scope.add_event_processor(_bare)
            yield scope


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
    the ``reason`` tag and keys the throttle. Sent without breadcrumbs, so
    the log lines before it cannot carry ids into the report. True when it
    was sent."""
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
        without_breadcrumbs=True,
    )
    return True


def reset_throttle() -> None:
    """Test seam: forget what was sent."""
    _last_sent.clear()
