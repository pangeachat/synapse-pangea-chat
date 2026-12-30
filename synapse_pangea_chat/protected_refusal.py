"""A refusal by the Protected course controls (pangeachat/.github#799,
``student_invitations/controls.py``), as Synapse raises it to a module that
changes a membership for someone: a ``SynapseError`` 403 whose body carries
the refusing control. An endpoint that catches failures broadly answers this
one as the 403 it is, never as a server fault or an unknown code."""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

from synapse.api.errors import SynapseError

# The refusing control, as "<group>.<control>", in the error body.
CONTROL_FIELD = "org.pangea.control"
# Whose course the refusing control belongs to: the requester's own
# managing course ("you") or the other party's ("them"); "you" when both.
CONTROL_BY_FIELD = "org.pangea.control_by"
# The control named when the controls refused because they could not be read:
# a fault, not a course's setting.
UNAVAILABLE = "unavailable"
YOU = "you"
THEM = "them"
_requester: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "pangea_protected_requester", default=None
)


def control_of(error: BaseException) -> Optional[str]:
    """The control that refused, or None for any other failure."""
    if not isinstance(error, SynapseError) or error.code != 403:
        return None
    control = error.error_dict(None).get(CONTROL_FIELD)
    return control if isinstance(control, str) else None


@contextmanager
def acting_for(requester: str) -> Iterator[None]:
    """Membership changes made inside are judged for ``requester``: whose
    control a refusal names (``control_by``) is said for them, though the
    module sends the change as someone else, as a course admin inviting a
    student for their class code. A requester who is no party, as a server
    admin, hears "them" for every control."""
    token = _requester.set(requester)
    try:
        yield
    finally:
        _requester.reset(token)


def requester() -> Optional[str]:
    """The requester ``acting_for`` set, or None outside one."""
    return _requester.get()


def control_by(error: BaseException) -> str:
    """Whose control the refusal named, as the controls said it."""
    said = (
        error.error_dict(None).get(CONTROL_BY_FIELD)
        if isinstance(error, SynapseError)
        else None
    )
    return said if said in (YOU, THEM) else YOU


def is_own_choice(control: Optional[str], by: str) -> bool:
    """A refusal to expect, not to report: a course managing the requester has
    the control off, as its admins chose. Not controls that could not be read
    (``UNAVAILABLE``), nor the other party's control (``THEM``)."""
    return control not in (None, UNAVAILABLE) and by == YOU


def refusal_body(control: str, by: str) -> Dict[str, Any]:
    """The answer to the caller, in the shape of the controls' other
    refusals: ``M_FORBIDDEN``, the control and whose it is."""
    return {
        "errcode": "M_FORBIDDEN",
        "error": "Not allowed by the course that manages this account",
        CONTROL_FIELD: control,
        CONTROL_BY_FIELD: by,
    }
