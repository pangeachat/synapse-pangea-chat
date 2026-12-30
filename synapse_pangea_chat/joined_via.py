"""How a member joined, as the module's own membership writes name it
(pangeachat/.github#799): ``org.pangea.joined_via`` is ``code``, ``claim``,
``instructor`` or, on the invitation into a student's analytics room,
``share`` (``course_share``). The Protected course rules refuse the key, and the
``pangea.course_management`` event, on any event not written under
``module_write``. A leaf module, so membership paths import it freely."""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Tuple

JOINED_VIA = "org.pangea.joined_via"
VIA_CODE = "code"
VIA_CLAIM = "claim"
VIA_INSTRUCTOR = "instructor"
VIA_SHARE = "share"

# Follows the await chain into Synapse's event creation, as
# blocked_join_gate.server_initiated_entry does.
_module_write = contextvars.ContextVar("pangea_module_write", default=False)


@contextmanager
def module_write() -> Iterator[None]:
    token = _module_write.set(True)
    try:
        yield
    finally:
        _module_write.reset(token)


def is_module_write() -> bool:
    return _module_write.get()


def named(via: str) -> Dict[str, Any]:
    return {JOINED_VIA: via}


class HistoryUnreadable(RuntimeError):
    """An earlier membership event is gone, so nobody can say how they left."""


async def rejoin_via(store: Any, join: Any) -> Tuple[bool, bool]:
    """Whether ``join`` brings back someone who had left, been removed or been
    banned, read back through the invitations and requests to join that led
    to it, and whether the join or the invitation it accepts names the
    module's instructor path. A join that follows a join is a profile
    change, not a return. History that cannot be read raises: a role is
    neither kept nor taken on a guess. The walk ends only on an answer: each step is one earlier
    membership event, and requests to join are rate-limited."""
    instructor = join.content.get(JOINED_VIA) == VIA_INSTRUCTOR
    prior_id = join.unsigned.get("replaces_state")
    accepted = True
    while True:
        if not isinstance(prior_id, str):
            return False, instructor
        prior = await store.get_event(prior_id, allow_none=True)
        if prior is None:
            raise HistoryUnreadable(f"could not read the membership event {prior_id}")
        membership = prior.content.get("membership")
        if membership in ("leave", "ban"):
            return True, instructor
        if membership not in ("invite", "knock"):
            return False, instructor
        if membership == "invite" and accepted:
            instructor = instructor or prior.content.get(JOINED_VIA) == VIA_INSTRUCTOR
        accepted = False
        prior_id = prior.unsigned.get("replaces_state")
