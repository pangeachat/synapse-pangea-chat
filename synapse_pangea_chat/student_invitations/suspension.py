"""Suspending a managed student's account (pangeachat/.github#1054).

A Protected course's admin suspends or reinstates a student that course
manages, and nobody else: not another course's admin, not a student their
course does not manage (or manages only by asking, or graduated), not one who
is the course's admin. Synapse's own account suspension (MSC3823, the
``users.suspended`` flag Synapse's admin API sets) enforces it: a suspended
account can sign in, read, leave rooms, redact its own messages and report a
message, and cannot send any event, join, knock, invite, create a room or
change its profile. The module adds who may set it and the record of it.

``pangea_managed_suspension`` says which course suspended the account, who
and when; each suspend and reinstate is a row in the managed-account history.
An admin of any course managing the student may reinstate; graduating from
the last managing course ends it too (``after_graduation``). A suspension
Pangea's team set through Synapse's admin API has no row, and no course
changes it.
Synapse keeps one flag and the module learns of the team's changes only
through it, so a team suspension made while a course's row exists (on top of
the course's, or after the team lifted the course's through the admin API)
still reads as the course's, and its admins may lift it. Accepted: the team
suspends through the admin API rarely and can see the row.

The flag, the row and the history row are written in one transaction
(``store.set_suspended``), so concurrent changes on any process never leave
them apart.
"""

from __future__ import annotations

import inspect
from typing import Any, Collection, Optional, Set

from synapse.types import UserID

from synapse_pangea_chat.student_invitations.api import (
    FORBIDDEN,
    NOT_FOUND,
    Result,
    _bad,
    _conflict,
    valid_room_id,
)
from synapse_pangea_chat.student_invitations.claim import now_ms
from synapse_pangea_chat.student_invitations.events import SYSTEM
from synapse_pangea_chat.student_invitations.report import report_failure
from synapse_pangea_chat.student_invitations.store import BY_PANGEA, NOT_MANAGED

NOT_PROTECTED = ("ORG.PANGEA.NOT_PROTECTED", "The course is not Protected")
BY_PANGEA_ERROR = (
    "ORG.PANGEA.SUSPENDED_BY_PANGEA",
    "The account was suspended by Pangea, not by a course",
)
UNAVAILABLE = (
    503,
    {
        "error": "Could not change the account's suspension, try again",
        "errcode": "ORG.PANGEA.SUSPENSION_UNAVAILABLE",
    },
)
GRADUATED_DETAIL = "graduated"
# Synapse's datastore methods for the flag, private to Synapse: checked at
# startup so an upgrade that changes them stops the server instead of
# suspending nobody. The read is ``@cached``, whose descriptor hides its
# parameters, so only that it exists is checked.
NATIVE = {
    "get_user_suspended_status": (),
    "set_user_suspended_status_txn": ("txn", "user_id", "suspended"),
}
SYNAPSE_VERIFIED = "1.159.0"


def check_native_suspension(main: Any) -> None:
    for name, params in NATIVE.items():
        method = getattr(main, name, None)
        if not callable(method):
            problem = "is missing"
        elif tuple(inspect.signature(method).parameters)[: len(params)] != params:
            problem = f"does not take {params}"
        else:
            continue
        raise RuntimeError(
            f"Account suspension: Synapse's datastore method {name} {problem}."
            f" It was verified against matrix-synapse {SYNAPSE_VERIFIED}."
        )


def _user_id(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not UserID.is_valid(value):
        return None
    return value


class NativeFlag:
    """Synapse's ``users.suspended``, inside a module transaction: read from
    the table, written through Synapse's own transaction method, which also
    drops its cached answer on every process."""

    def __init__(self, main: Any) -> None:
        self._main = main

    def read_txn(self, txn: Any, user_id: str) -> bool:
        txn.execute("SELECT suspended FROM users WHERE name = ?", (user_id,))
        raw = txn.fetchone()
        return bool(raw[0]) if raw is not None else False

    def set_txn(self, txn: Any, user_id: str, suspended: bool) -> None:
        self._main.set_user_suspended_status_txn(txn, user_id, suspended)


class Suspensions:
    def __init__(self, api: Any, store: Any, admins: Any, controls: Any) -> None:
        self._main = api._hs.get_datastores().main
        self._store = store
        self._admins = admins
        self._controls = controls
        self._flag = NativeFlag(self._main)
        self._is_mine = api.is_mine

    def check(self) -> None:
        check_native_suspension(self._main)

    async def is_suspended(self, user_id: str) -> bool:
        """Synapse's flag, whoever set it. Cached by Synapse."""
        return bool(await self._main.get_user_suspended_status(user_id))

    async def suspended(self, user_ids: Collection[str]) -> Set[str]:
        return {u for u in user_ids if await self.is_suspended(u)}

    # --- the course admin's route ---

    async def set(self, caller: str, body: Any) -> Result:
        """``{"room_id", "user_id", "suspended": bool}``, with the course
        admin's own token."""
        args = body if isinstance(body, dict) else {}
        room_id = valid_room_id(args.get("room_id"))
        user_id = _user_id(args.get("user_id"))
        wanted = args.get("suspended")
        if room_id is None or user_id is None or not isinstance(wanted, bool):
            return _bad("'room_id', 'user_id' and boolean 'suspended' are required")
        if not self._is_mine(user_id):
            # Synapse suspends only its own accounts.
            return _bad("'user_id' must be an account on this server")
        if not await self._admins.is_course_admin(room_id, caller):
            return 403, FORBIDDEN
        if not await self._admins.is_protected(room_id):
            return _conflict(*NOT_PROTECTED)
        if not await self._manages(room_id, user_id):
            return 404, NOT_FOUND
        try:
            outcome = await self._store.set_suspended(
                room_id, user_id, wanted, caller, now_ms(), self._flag
            )
        except Exception as error:
            report_failure("account suspension", error, room=room_id, user=user_id)
            return UNAVAILABLE
        if outcome == BY_PANGEA:
            return _conflict(*BY_PANGEA_ERROR)
        if outcome == NOT_MANAGED:
            # Graduated or moved since the check above.
            return 404, NOT_FOUND
        return 200, {"user_id": user_id, "suspended": wanted}

    async def _manages(self, room_id: str, user_id: str) -> bool:
        """``room_id`` is a Protected course managing ``user_id``, who is not
        its admin (its controls skip an admin)."""
        courses = (await self._controls.managing([user_id])).get(user_id, [])
        return any(c.room_id == room_id and not c.is_admin for c in courses)

    # --- reads ---

    async def mine(self, caller: str) -> Result:
        """Whether the caller is suspended and, when a course did it, which,
        so the app can say who to ask; the choreographer reads it too."""
        suspended = await self.is_suspended(caller)
        record = await self._store.suspension(caller) if suspended else None
        return 200, {
            "suspended": suspended,
            "room_id": record["room_id"] if record is not None else None,
        }

    # --- graduation ---

    async def after_graduation(self, room_id: str, user_id: str) -> None:
        """Graduating from the last course managing the student ends a
        course's suspension of them, recorded in the graduating course. A
        course that starts managing them meanwhile keeps it: the write
        re-reads their records. Raises on a failure; graduating again
        repairs it."""
        if await self._store.suspension(user_id) is None:
            return
        if (await self._controls.managing([user_id])).get(user_id):
            return
        # The managed records read just now as not Protected (a claim in any
        # course writes one); any other found by the write keeps the pause. A
        # course among them turning Protected in this instant is not re-read:
        # the pause ends with the course that set it, and the newly Protected
        # course may suspend the student itself.
        rows = await self._store.managing_courses([user_id])
        record = await self._store.managed_record(user_id, room_id)
        actor = (record or {}).get("graduated_by") or SYSTEM
        await self._store.set_suspended(
            room_id,
            user_id,
            False,
            actor,
            now_ms(),
            self._flag,
            detail=GRADUATED_DETAIL,
            managing=False,
            unprotected=frozenset(rows.get(user_id, [])),
        )
