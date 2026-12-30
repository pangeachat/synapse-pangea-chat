"""Failure reporting for the student invitation paths: ids and counts only.

An exception raised around an invitation can quote its email (a database
error's DETAIL line, a template error), so neither its message nor its frames
are reported: the log line and the Sentry event carry the exception type and
the ids the caller passes. A Matrix error (``SynapseError``) adds its HTTP
status and errcode as tags, which say why without quoting its message. The
event's message is the cause alone, so Sentry
groups one cause as one issue whichever invitation or room it struck. ``capture_message`` is used instead of
``capture_exception`` because the latter ships each frame's local variables,
which here hold addresses.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from synapse.api.errors import SynapseError

try:
    import sentry_sdk  # type: ignore[import-not-found]
# silent-ok: sentry-sdk is an optional Synapse extra; without it reports are log-only
except ImportError:
    sentry_sdk = None

logger = logging.getLogger("synapse.module.synapse_pangea_chat.student_invitations")


def log_id(invitation_id: str) -> str:
    """The start of an invitation id, enough to find its row. A waiting
    invitation's full id reads its address through the public hint, so it never
    reaches a log or Sentry."""
    return invitation_id[:8]


def _matrix_tags(error: BaseException) -> Dict[str, str]:
    """A Matrix error's status and errcode: fixed values, never its message."""
    if not isinstance(error, SynapseError):
        return {}
    # ``Codes`` is a str Enum, whose str() is its member name on Python 3.11+.
    errcode = getattr(error.errcode, "value", error.errcode)
    return {"http_status": str(error.code), "errcode": str(errcode)}


def report_failure(
    what: str, error: BaseException, *, step: Optional[str] = None, **ids: Any
) -> None:
    """``step`` names which part of ``what`` failed, as a tag: a fixed value of
    the caller's, never anything read from the error's message."""
    if "invitation" in ids:
        ids["invitation"] = log_id(ids["invitation"])
    cause = f"{what} failed ({type(error).__name__})"
    tags = _matrix_tags(error)
    if step is not None:
        tags["step"] = step
    detail = " ".join(
        f"{key}={value}" for key, value in [*tags.items(), *sorted(ids.items())]
    )
    # Logged at WARNING: Synapse's Sentry logging integration makes an event of
    # every ERROR record, which would report this failure a second time, under
    # one issue for every cause. The capture below is its one event, named by
    # its cause so each cause is its own issue, with the ids beside it.
    logger.warning("%s", f"{cause} {detail}".rstrip())
    if sentry_sdk is not None:
        sentry_sdk.capture_message(
            cause, level="error", tags=tags, contexts={"pangea": ids}
        )
