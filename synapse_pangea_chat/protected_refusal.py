"""A refusal by the Protected course controls (pangeachat/.github#799,
``student_invitations/controls.py``), as Synapse raises it to a module that
changes a membership for someone: a ``SynapseError`` 403 whose body carries
the refusing control. An endpoint that catches failures broadly answers this
one as the 403 it is, never as a server fault or an unknown code."""

from __future__ import annotations

from typing import Any, Dict, Optional

from synapse.api.errors import SynapseError

# The refusing control, as "<group>.<control>", in the error body.
CONTROL_FIELD = "org.pangea.control"


def control_of(error: BaseException) -> Optional[str]:
    """The control that refused, or None for any other failure."""
    if not isinstance(error, SynapseError) or error.code != 403:
        return None
    control = error.error_dict(None).get(CONTROL_FIELD)
    return control if isinstance(control, str) else None


def refusal_body(control: str) -> Dict[str, Any]:
    """The answer to the caller, in the shape of the controls' other
    refusals: ``M_FORBIDDEN`` and the control."""
    return {
        "errcode": "M_FORBIDDEN",
        "error": "Not allowed by the course that manages this account",
        CONTROL_FIELD: control,
    }
