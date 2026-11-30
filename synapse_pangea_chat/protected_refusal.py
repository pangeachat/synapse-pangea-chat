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
# Whose course the refusing control belongs to: the requester's own
# managing course ("you") or the other party's ("them"); "you" when both.
CONTROL_BY_FIELD = "org.pangea.control_by"
YOU = "you"
THEM = "them"
# Set on a refusal the module's own membership write met: (sender, target),
# so an endpoint can say whose control it was for its own caller.
PARTIES_ATTR = "pangea_parties"


def control_of(error: BaseException) -> Optional[str]:
    """The control that refused, or None for any other failure."""
    if not isinstance(error, SynapseError) or error.code != 403:
        return None
    control = error.error_dict(None).get(CONTROL_FIELD)
    return control if isinstance(control, str) else None


def control_by(error: BaseException, caller: str) -> str:
    """Whose course the refusing control belongs to, for ``caller``. The
    refusal says it for the membership change's sender; a write the module
    made for someone records its (sender, target), so the target, the
    caller of a code join, hears the other side, and a caller who is
    neither, as a server admin, hears "them"."""
    said = (
        error.error_dict(None).get(CONTROL_BY_FIELD)
        if isinstance(error, SynapseError)
        else None
    )
    said = said if said in (YOU, THEM) else YOU
    parties = getattr(error, PARTIES_ATTR, None)
    if parties is None:
        return said
    sender, target = parties
    if caller == sender:
        return said
    if caller == target:
        return THEM if said == YOU else YOU
    return THEM


def mark_parties(error: BaseException, sender: str, target: str) -> None:
    """Record on a refusal which membership change met it (``control_by``)."""
    if control_of(error) is not None:
        setattr(error, PARTIES_ATTR, (sender, target))


def refusal_body(control: str, by: str) -> Dict[str, Any]:
    """The answer to the caller, in the shape of the controls' other
    refusals: ``M_FORBIDDEN``, the control and whose it is."""
    return {
        "errcode": "M_FORBIDDEN",
        "error": "Not allowed by the course that manages this account",
        CONTROL_FIELD: control,
        CONTROL_BY_FIELD: by,
    }
