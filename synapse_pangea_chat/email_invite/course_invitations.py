"""Durable, roomless course preparations and provisioning reservations.

A permanent creation reservation is intentional: lease expiry is not evidence
that Synapse did not create a room. Recovery locates the immutable create-event
marker, and never starts a second creation on an uncertain operation.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from uuid import uuid4

from synapse.api.errors import SynapseError
from synapse.storage.engines import PostgresEngine
from synapse.util.threepids import canonicalise_email

from synapse_pangea_chat.email_invite.course_claims import admin_code_digest
from synapse_pangea_chat.schema_lock import lock_schema

# A request key is returned to its claimant only when it is an identifier such
# as ``conference-signup:<id>`` or a record id: a caller may prepare under any
# text, and a key that could hold an address is not the claimant's to read.
SHAREABLE_REQUEST_KEY = re.compile(r"[A-Za-z0-9:_-]{1,200}")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS pangea_course_invitation (
        invitation_id TEXT PRIMARY KEY, operator_id TEXT NOT NULL,
        request_key TEXT NOT NULL, input_digest TEXT NOT NULL,
        specification TEXT NOT NULL, requested_email TEXT,
        status TEXT NOT NULL, claimant TEXT, room_id TEXT,
        created_at_ms BIGINT NOT NULL, completed_at_ms BIGINT,
        UNIQUE(operator_id, request_key))""",
    """CREATE TABLE IF NOT EXISTS pangea_course_invitation_code (
        digest TEXT PRIMARY KEY, invitation_id TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS pangea_course_invitation_delivery (
        attempt_id TEXT PRIMARY KEY, invitation_id TEXT NOT NULL,
        created_at_ms BIGINT NOT NULL, finished_at_ms BIGINT,
        outcome TEXT NOT NULL)""",
    # Retired: the caller-rendered email once sent at the claim. Nothing reads or writes it
    # now (the claim email is read from the CMS, claim_email_copy.py); the table is left in
    # place so no deploy drops data.
    """CREATE TABLE IF NOT EXISTS pangea_course_invitation_claimed_email (
        invitation_id TEXT PRIMARY KEY, subject TEXT NOT NULL, html TEXT NOT NULL,
        text TEXT NOT NULL, receiving_reason TEXT NOT NULL,
        stored_at_ms BIGINT NOT NULL)""",
    # Each course plan replacement, for status reads (create-course-space,
    # "Replacing the course plan").
    """CREATE TABLE IF NOT EXISTS pangea_course_invitation_replacement (
        invitation_id TEXT NOT NULL, replaced_at_ms BIGINT NOT NULL,
        previous_course_plan_id TEXT, course_plan_id TEXT NOT NULL,
        operator_id TEXT NOT NULL)""",
)
#: Columns added after their tables were first created, by table: each is added in place
#: on first use. ``delivery_email`` is where the caller last asked the invitation's mail
#: to go; ``requested_email`` stays the address an account claims by without a link.
#: The claimed email's destinations are stored in their request form, as JSON.
#: ``claim_code`` is the code of the course's one claim link, kept while the
#: invitation is prepared so an administrator can read the link again
#: (create-course-space.instructions.md, "Managing an invitation"). It is read only
#: by ``claim_code`` and ``keep_claim_code``: never selected into a row or a status.
ADDED_COLUMNS = (
    ("pangea_course_invitation", "claim_code", "TEXT"),
    ("pangea_course_invitation", "delivery_email", "TEXT"),
    # When a course admin's teacher invitation is to be emailed, or NULL once it is
    # sent or when it was sent at once (teacher_invitations.py).
    ("pangea_course_invitation", "send_at_ms", "BIGINT"),
    ("pangea_course_invitation_claimed_email", "destination", "TEXT"),
    ("pangea_course_invitation_claimed_email", "secondary_destination", "TEXT"),
    ("pangea_course_invitation_claimed_email", "unsubscribe_url", "TEXT"),
)
REPLACED_FIELDS = ("course_plan_id", "title", "description")
COLUMNS = (
    "invitation_id",
    "status",
    "claimant",
    "room_id",
    "specification",
    "requested_email",
    "created_at_ms",
    "completed_at_ms",
)
SELECT = "SELECT " + ", ".join(COLUMNS) + " FROM pangea_course_invitation "


def _columns(txn, table, postgres):
    if postgres:
        txn.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = current_schema() AND table_name = ?",
            (table,),
        )
    else:
        txn.execute("SELECT name FROM pragma_table_info(?)", (table,))
    return {r[0] for r in txn.fetchall()}


def _json_or_none(value):
    return json.dumps(value, sort_keys=True) if value is not None else None


def unavailable() -> SynapseError:
    return SynapseError(
        404, "No rooms found with the access code", "ORG.PANGEA.CODE_NOT_FOUND"
    )


def invitation_kind(invitation) -> str:
    """``instructor`` for an additional-instructor invitation into an existing
    course, else ``course`` (the first claim, which creates the room)."""
    spec = invitation.get("specification") or {}
    return "instructor" if spec.get("kind") == "instructor" else "course"


#: The ``source`` of an invitation a course admin made on the dashboard.
DASHBOARD_SOURCE = "dashboard"


def invitation_source(invitation) -> str:
    """``dashboard`` for a course admin's teacher invitation, which this module
    emails itself, else ``operator``."""
    spec = invitation.get("specification") or {}
    return DASHBOARD_SOURCE if spec.get("source") == DASHBOARD_SOURCE else "operator"


def replacement_refusal(invitation) -> SynapseError | None:
    """Why this invitation's course plan cannot be replaced, or None. A
    completed course invitation is replaced in its room, not here."""
    if invitation["status"] == "revoked":
        reason = "A revoked invitation cannot be replaced"
    elif invitation_kind(invitation) == "instructor":
        reason = (
            "An additional-instructor invitation has no course plan of its own; "
            "change its course by room"
        )
    elif invitation["status"] == "provisioning":
        # Provisioning checks the room against the preparation it started from.
        reason = "A claim is creating this course; send the replacement again once it completes"
    elif invitation["status"] != "prepared":
        reason = "Only a prepared invitation's preparation can be replaced"
    else:
        return None
    return SynapseError(409, reason, additional_fields={"status": invitation["status"]})


def recovery_required() -> SynapseError:
    return SynapseError(
        503,
        "Course provisioning requires recovery; retry this invitation",
        "ORG.PANGEA.CLAIM_RECOVERY_REQUIRED",
    )


class CourseInvitationStore:
    def __init__(self, homeserver: Any):
        self.db = homeserver.get_datastores().main.db_pool
        self.ready = False

    async def ensure(self):
        if self.ready:
            return

        def create(txn):
            lock_schema(txn)
            for sql in SCHEMA:
                txn.execute(sql)
            postgres = isinstance(getattr(txn, "database_engine", None), PostgresEngine)
            for table, column, kind in ADDED_COLUMNS:
                if column in _columns(txn, table, postgres):
                    continue
                # Every process runs this on first use; on Postgres one that loses the
                # race waits on the table lock and must then find the column added.
                txn.execute(
                    f"ALTER TABLE {table} ADD COLUMN "
                    + ("IF NOT EXISTS " if postgres else "")
                    + f"{column} {kind}"
                )

        await self.db.runInteraction("pangea_invitation_schema", create)
        self.ready = True

    @staticmethod
    def row(row):
        if row is None:
            return None
        result = dict(zip(COLUMNS, row))
        result["specification"] = json.loads(result["specification"])
        return result

    async def prepare(
        self, operator, key, spec, email, code, now, room_id=None, send_at_ms=None
    ):
        """Insert a prepared invitation, or find the one this operator's key
        already names. With ``room_id`` the invitation targets that existing
        course (an instructor invitation) and is identified by room and
        address; without it, by the course specification and address.
        ``send_at_ms`` sets when a course admin's teacher invitation is
        emailed; it is written only with a new row."""
        await self.ensure()
        invitation_id = str(uuid4())
        identity = (
            {"room_id": room_id, "email": email}
            if room_id
            else {"spec": spec, "email": email}
        )
        canonical = json.dumps(identity, sort_keys=True)
        digest = hashlib.sha256(canonical.encode()).hexdigest()

        def insert(txn):
            txn.execute(
                """INSERT INTO pangea_course_invitation
                (invitation_id, operator_id, request_key, input_digest,
                 specification, requested_email, status, room_id, created_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, 'prepared', ?, ?)
                ON CONFLICT (operator_id, request_key) DO NOTHING""",
                (
                    invitation_id,
                    operator,
                    key,
                    digest,
                    json.dumps(spec),
                    email,
                    room_id,
                    now,
                ),
            )

            created = txn.rowcount == 1
            txn.execute(
                "SELECT invitation_id, input_digest FROM pangea_course_invitation WHERE operator_id = ? AND request_key = ?",
                (operator, key),
            )
            found, old_digest = txn.fetchone()
            if old_digest != digest:
                raise SynapseError(409, "Request key already used with different input")
            if created:
                txn.execute(
                    "INSERT INTO pangea_course_invitation_code VALUES (?, ?)",
                    (admin_code_digest(code), found),
                )
                txn.execute(
                    "UPDATE pangea_course_invitation SET claim_code = ?, send_at_ms = ?"
                    " WHERE invitation_id = ?",
                    (code, send_at_ms, found),
                )
            return found, created

        return await self.db.runInteraction("pangea_invitation_prepare", insert)

    async def get(self, invitation_id):
        await self.ensure()

        def select(txn):
            txn.execute(SELECT + "WHERE invitation_id = ?", (invitation_id,))
            return self.row(txn.fetchone())

        return await self.db.runInteraction("pangea_invitation_get", select)

    async def for_code(self, code):
        await self.ensure()

        def select(txn):
            txn.execute(
                "SELECT invitation_id FROM pangea_course_invitation_code WHERE digest = ?",
                (admin_code_digest(code),),
            )
            row = txn.fetchone()
            return row[0] if row else None

        ident = await self.db.runInteraction("pangea_invitation_code", select)
        return await self.get(ident) if ident else None

    async def prepared_for_link(self, invitation_id, code):
        """``(specification, requested_email, delivery_email)`` of the prepared
        invitation whose claim link carries this id and code, else None. One
        query matches both, so a wrong id and a wrong code look the same."""
        await self.ensure()

        def select(txn):
            txn.execute(
                "SELECT i.specification, i.requested_email, i.delivery_email"
                " FROM pangea_course_invitation i"
                " JOIN pangea_course_invitation_code c"
                " ON c.invitation_id = i.invitation_id"
                " WHERE i.invitation_id = ? AND c.digest = ? AND i.status = 'prepared'",
                (invitation_id, admin_code_digest(code)),
            )
            row = txn.fetchone()
            return (json.loads(row[0]), row[1], row[2]) if row else None

        return await self.db.runInteraction("pangea_invitation_for_link", select)

    async def claim_code(self, invitation_id):
        """``(status, code)`` of the invitation's claim link, or None when there
        is no such invitation. The code is None for an invitation prepared
        before links were kept, until ``keep_claim_code`` gives it one."""
        await self.ensure()

        def select(txn):
            txn.execute(
                "SELECT status, claim_code FROM pangea_course_invitation WHERE invitation_id = ?",
                (invitation_id,),
            )
            row = txn.fetchone()
            return (row[0], row[1]) if row else None

        return await self.db.runInteraction("pangea_invitation_claim_code", select)

    async def keep_claim_code(self, invitation_id, code):
        """Make ``code`` the prepared invitation's claim link unless it already
        has one, and return the link's code either way: two first reads at once
        settle on one link. Links already emailed keep claiming through their
        fingerprints."""
        await self.ensure()

        def keep(txn):
            # Serializes against a claim's reservation, a revoke and another keep.
            txn.execute(
                "UPDATE pangea_course_invitation SET claim_code = COALESCE(claim_code, ?)"
                " WHERE invitation_id = ? AND status = 'prepared'",
                (code, invitation_id),
            )
            if txn.rowcount != 1:
                raise SynapseError(409, "Only a prepared invitation has a claim link")
            txn.execute(
                "SELECT claim_code FROM pangea_course_invitation WHERE invitation_id = ?",
                (invitation_id,),
            )
            kept = txn.fetchone()[0]
            if kept != code:
                return kept
            txn.execute(
                "INSERT INTO pangea_course_invitation_code VALUES (?, ?) ON CONFLICT (digest) DO NOTHING",
                (admin_code_digest(code), invitation_id),
            )
            txn.execute(
                "SELECT invitation_id FROM pangea_course_invitation_code WHERE digest = ?",
                (admin_code_digest(code),),
            )
            if txn.fetchone()[0] != invitation_id:
                # Raising rolls the kept code back with it.
                raise SynapseError(503, "Claim code collision; retry")
            return kept

        return await self.db.runInteraction("pangea_invitation_keep_code", keep)

    async def code_in_use(self, code):
        return await self.for_code(code) is not None

    async def prepared_for_emails(self, emails):
        """Prepared invitations requested from any of ``emails``.

        Addresses are compared as Synapse stores verified ones
        (``canonicalise_email``): SQL ``LOWER`` folds only ASCII, so a
        requested ``JÖRG@schule.de`` would miss the stored ``jörg@schule.de``.
        Completed invitations have no address left to match, and revoked ones
        are excluded by status.
        """
        await self.ensure()
        wanted = {canonicalise_email(email) for email in emails}
        if not wanted:
            return []

        def select(txn):
            txn.execute(
                SELECT
                + "WHERE status = 'prepared' AND requested_email IS NOT NULL"
                + " ORDER BY created_at_ms, invitation_id"
            )
            return [self.row(r) for r in txn.fetchall()]

        rows = await self.db.runInteraction("pangea_invitation_for_emails", select)
        return [r for r in rows if canonicalise_email(r["requested_email"]) in wanted]

    async def claimed_by(self, user):
        """The course invitations ``user`` claimed to completion, oldest first:
        each one's id, course room, completion time and the request key its
        caller prepared it under, which names the request the course was built
        for (``None`` unless it is a plain identifier, see
        ``SHAREABLE_REQUEST_KEY``). An additional-instructor invitation is not a
        course claim and is left out, as is one revoked after its claim. Never
        the address."""
        await self.ensure()

        def select(txn):
            txn.execute(
                "SELECT request_key, "
                + SELECT[len("SELECT ") :]
                + "WHERE claimant = ? AND status = 'completed'"
                + " ORDER BY completed_at_ms, invitation_id",
                (user,),
            )
            return [(r[0], self.row(r[1:])) for r in txn.fetchall()]

        rows = await self.db.runInteraction("pangea_invitation_claimed_by", select)
        return [
            {
                "invitation_id": r["invitation_id"],
                "room_id": r["room_id"],
                "completed_at_ms": r["completed_at_ms"],
                "request_key": (
                    key if key and SHAREABLE_REQUEST_KEY.fullmatch(key) else None
                ),
            }
            for key, r in rows
            if invitation_kind(r) == "course"
        ]

    async def reserve_creation(self, invitation_id, user):
        await self.ensure()

        def reserve(txn):
            txn.execute(
                """UPDATE pangea_course_invitation SET status = 'provisioning', claimant = ?
                WHERE invitation_id = ? AND status = 'prepared' AND claimant IS NULL""",
                (user, invitation_id),
            )
            created = txn.rowcount == 1
            txn.execute(SELECT + "WHERE invitation_id = ?", (invitation_id,))
            row = self.row(txn.fetchone())
            if not row or row["status"] == "revoked" or row["claimant"] != user:
                raise unavailable()
            return row, created

        return await self.db.runInteraction("pangea_invitation_reserve", reserve)

    async def associate(self, invitation_id, user, room_id):
        def update(txn):
            txn.execute(
                """UPDATE pangea_course_invitation SET room_id = ?
                WHERE invitation_id = ? AND claimant = ? AND status = 'provisioning'
                AND (room_id IS NULL OR room_id = ?)""",
                (room_id, invitation_id, user, room_id),
            )
            if txn.rowcount != 1:
                raise recovery_required()

        await self.db.runInteraction("pangea_invitation_associate", update)

    async def complete(self, invitation_id, user, room_id, now):
        # Share-kit debt and completion commit together. The legacy notifier
        # owns delivery/retries and clearing the requesting address thereafter.
        def update(txn):
            txn.execute(
                """UPDATE pangea_course_invitation SET status = 'completed', completed_at_ms = ?
                WHERE invitation_id = ? AND claimant = ? AND room_id = ? AND status = 'provisioning'""",
                (now, invitation_id, user, room_id),
            )
            if txn.rowcount != 1:
                txn.execute(
                    "SELECT status FROM pangea_course_invitation WHERE invitation_id = ? AND claimant = ?",
                    (invitation_id, user),
                )
                row = txn.fetchone()
                if not row or row[0] != "completed":
                    raise recovery_required()
                return
            # The share kit goes where the caller last sent this invitation's mail.
            txn.execute(
                "SELECT COALESCE(delivery_email, requested_email) FROM pangea_course_invitation"
                " WHERE invitation_id = ?",
                (invitation_id,),
            )
            email = txn.fetchone()[0]
            # An unguessable non-code fingerprint prevents the legacy backfill
            # from making a second usable grant for this completed invitation.
            txn.execute(
                """INSERT INTO pangea_course_claim
                (room_id, requested_email, admin_code_sha256, created_at_ms, claimed_by, claimed_at_ms, promoted_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (room_id, email, "invitation:" + invitation_id, now, user, now, now),
            )
            txn.execute(
                "UPDATE pangea_course_invitation SET requested_email = NULL, delivery_email = NULL,"
                " claim_code = NULL WHERE invitation_id = ?",
                (invitation_id,),
            )

        await self.db.runInteraction("pangea_invitation_complete", update)

    async def complete_instructor(self, invitation_id, user, room_id, now):
        """Completion of an additional-instructor invitation: the grant is
        recorded and the requesting address cleared. No claim row is written
        and nothing owes a share kit — the instructor claim transfers no
        ownership (knock-with-code.instructions.md, "Codes, share kit and
        existing courses")."""

        def update(txn):
            txn.execute(
                """UPDATE pangea_course_invitation
                SET status = 'completed', completed_at_ms = ?, requested_email = NULL,
                    delivery_email = NULL, claim_code = NULL
                WHERE invitation_id = ? AND claimant = ? AND room_id = ? AND status = 'provisioning'""",
                (now, invitation_id, user, room_id),
            )
            if txn.rowcount == 1:
                return
            txn.execute(
                "SELECT status FROM pangea_course_invitation WHERE invitation_id = ? AND claimant = ?",
                (invitation_id, user),
            )
            row = txn.fetchone()
            if not row or row[0] != "completed":
                raise recovery_required()

        await self.db.runInteraction("pangea_invitation_complete_instructor", update)

    async def list_instructor(self, status):
        """Instructor invitations in ``status``, newest first, as ``status()``
        reports them, each with the ``request_key`` its caller prepared it under.
        Never the address."""
        await self.ensure()

        def select(txn):
            txn.execute(
                "SELECT request_key, "
                + SELECT[len("SELECT ") :]
                + "WHERE status = ? ORDER BY created_at_ms DESC, invitation_id",
                (status,),
            )
            return [(r[0], self.row(r[1:])) for r in txn.fetchall()]

        rows = await self.db.runInteraction("pangea_invitation_list", select)
        return [
            {**await self.status(row["invitation_id"]), "request_key": key}
            for key, row in rows
            if invitation_kind(row) == "instructor"
        ]

    async def begin_delivery(self, invitation_id, code, now):
        attempt = str(uuid4())

        def reserve(txn):
            # Serialize against claimant reservation and revocation.
            txn.execute(
                "UPDATE pangea_course_invitation SET status = status WHERE invitation_id = ? AND status = 'prepared'",
                (invitation_id,),
            )
            if txn.rowcount != 1:
                raise SynapseError(409, "Invitation is not available for reminders")
            txn.execute(
                "INSERT INTO pangea_course_invitation_code VALUES (?, ?) ON CONFLICT (digest) DO NOTHING",
                (admin_code_digest(code), invitation_id),
            )
            txn.execute(
                "SELECT invitation_id FROM pangea_course_invitation_code WHERE digest = ?",
                (admin_code_digest(code),),
            )
            if txn.fetchone()[0] != invitation_id:
                raise SynapseError(503, "Claim code collision; retry delivery")
            txn.execute(
                "INSERT INTO pangea_course_invitation_delivery VALUES (?, ?, ?, NULL, 'uncertain')",
                (attempt, invitation_id, now),
            )

        await self.db.runInteraction("pangea_invitation_delivery_begin", reserve)
        return attempt

    async def finish_delivery(self, attempt, outcome, now):
        def update(txn):
            txn.execute(
                "UPDATE pangea_course_invitation_delivery SET outcome = ?, finished_at_ms = ? WHERE attempt_id = ?",
                (outcome, now, attempt),
            )

        await self.db.runInteraction("pangea_invitation_delivery_finish", update)

    async def delivery_address(self, invitation_id):
        """Where this invitation's mail goes: the address the caller last gave, else
        the requesting address. None once the invitation no longer holds one."""
        await self.ensure()

        def read(txn):
            txn.execute(
                "SELECT COALESCE(delivery_email, requested_email) FROM pangea_course_invitation"
                " WHERE invitation_id = ?",
                (invitation_id,),
            )
            row = txn.fetchone()
            return row[0] if row else None

        return await self.db.runInteraction("pangea_invitation_delivery_address", read)

    async def set_delivery_address(self, invitation_id, email):
        """Send this prepared invitation's mail, and its share kit at the claim, to
        ``email`` from now on. The requesting address, which an account claims by
        without a link, is unchanged. False when the invitation is no longer
        prepared."""
        await self.ensure()

        def update(txn):
            txn.execute(
                "UPDATE pangea_course_invitation SET delivery_email = ?"
                " WHERE invitation_id = ? AND status = 'prepared'",
                (email, invitation_id),
            )
            return txn.rowcount == 1

        return await self.db.runInteraction("pangea_invitation_set_delivery", update)

    async def replace_preparation(
        self, invitation_id, expected, replacement, operator, now, dry_run=False
    ):
        """Replace a prepared invitation's quest, title and description, so the
        claim provisions from them. Checked and written in one transaction: it
        lands before a claim reserves the invitation, or it is refused.
        ``replacement`` holds the new ``REPLACED_FIELDS``."""
        await self.ensure()

        def update(txn):
            txn.execute(
                SELECT.replace("SELECT ", "SELECT specification AS raw, ", 1)
                + "WHERE invitation_id = ?",
                (invitation_id,),
            )
            found = txn.fetchone()
            if found is None:
                raise SynapseError(404, "Invitation not found")
            raw, row = found[0], self.row(found[1:])
            refusal = replacement_refusal(row)
            if refusal:
                raise refusal
            spec = row["specification"]
            current = spec.get("course_plan_id")
            if current != expected:
                raise SynapseError(
                    409,
                    "Invitation holds a different quest than expected",
                    additional_fields={"current_course_plan_id": current},
                )
            changes = [f for f in REPLACED_FIELDS if spec.get(f) != replacement[f]]
            if changes and not dry_run:
                # Guarded by status and by the stored text, so a claim or another
                # replacement that committed since the read is never overwritten:
                # the update finds no row, or fails to serialize and is retried.
                txn.execute(
                    """UPDATE pangea_course_invitation SET specification = ?
                    WHERE invitation_id = ? AND status = 'prepared' AND specification = ?""",
                    (json.dumps({**spec, **replacement}), invitation_id, raw),
                )
                if txn.rowcount != 1:
                    raise SynapseError(
                        409, "Invitation changed while it was replaced; read it again"
                    )
                if current != replacement["course_plan_id"]:
                    self._record(
                        txn, invitation_id, current, replacement, operator, now
                    )
            return {
                "previous_course_plan_id": current,
                "course_plan_id": replacement["course_plan_id"],
                "changes": changes,
            }

        return await self.db.runInteraction("pangea_invitation_replace", update)

    async def record_replacement(
        self, invitation_id, previous, replacement, operator, now
    ):
        """Record a replacement the claimed course's room accepted, and keep the
        preparation's quest in step with it. One already recorded is not recorded
        again, so two requests that both passed the room check make one record.
        True when this call recorded it."""
        await self.ensure()

        def update(txn):
            txn.execute(
                "SELECT specification FROM pangea_course_invitation WHERE invitation_id = ? AND status = 'completed'",
                (invitation_id,),
            )
            found = txn.fetchone()
            if found is None:
                raise SynapseError(
                    409, "Invitation changed while its course was replaced"
                )
            spec = json.loads(found[0])
            if spec.get("course_plan_id") == replacement["course_plan_id"]:
                return False
            spec.update(replacement)
            txn.execute(
                "UPDATE pangea_course_invitation SET specification = ? WHERE invitation_id = ?",
                (json.dumps(spec), invitation_id),
            )
            self._record(txn, invitation_id, previous, replacement, operator, now)
            return True

        return await self.db.runInteraction(
            "pangea_invitation_record_replacement", update
        )

    @staticmethod
    def _record(txn, invitation_id, previous, replacement, operator, now):
        txn.execute(
            """INSERT INTO pangea_course_invitation_replacement
            (invitation_id, replaced_at_ms, previous_course_plan_id, course_plan_id, operator_id)
            VALUES (?, ?, ?, ?, ?)""",
            (invitation_id, now, previous, replacement["course_plan_id"], operator),
        )

    async def status(self, invitation_id):
        row = await self.get(invitation_id)
        if row is None:
            raise SynapseError(404, "Invitation not found")

        def deliveries(txn):
            txn.execute(
                """SELECT attempt_id, created_at_ms, finished_at_ms, outcome
                FROM pangea_course_invitation_delivery WHERE invitation_id = ? ORDER BY created_at_ms, attempt_id""",
                (invitation_id,),
            )
            return [
                dict(
                    zip(("attempt_id", "created_at_ms", "finished_at_ms", "outcome"), r)
                )
                for r in txn.fetchall()
            ]

        result = {
            k: row[k]
            for k in (
                "invitation_id",
                "status",
                "room_id",
                "claimant",
                "created_at_ms",
                "completed_at_ms",
            )
        }

        def replacements(txn):
            txn.execute(
                """SELECT replaced_at_ms, previous_course_plan_id, course_plan_id
                FROM pangea_course_invitation_replacement WHERE invitation_id = ?
                ORDER BY replaced_at_ms""",
                (invitation_id,),
            )
            return [
                dict(
                    zip(
                        ("replaced_at_ms", "previous_course_plan_id", "course_plan_id"),
                        r,
                    )
                )
                for r in txn.fetchall()
            ]

        result["kind"] = invitation_kind(row)
        # Who emails it: a course admin's teacher invitation from the dashboard is
        # emailed by this module (teacher_invitations.py), so the engagement
        # runner leaves it alone; anything else is the operator's to email.
        result["source"] = invitation_source(row)
        # An instructor invitation joins an existing course; its quest is the room's.
        result["course_plan_id"] = (
            row["specification"].get("course_plan_id")
            if result["kind"] == "course"
            else None
        )
        result["replacements"] = await self.db.runInteraction(
            "pangea_invitation_replacements", replacements
        )
        result["deliveries"] = await self.db.runInteraction(
            "pangea_invitation_deliveries", deliveries
        )

        # One of unsent, accepted, failed or uncertain, or contact_refused, contact_suppressed or
        # contact_check_failed when the contact's standing stopped the email before it was sent.
        # Accepted means the mail server took the message, short of the inbox; an uncertain
        # attempt is reconciled before a resend.
        result["delivery_outcome"] = (
            result["deliveries"][-1]["outcome"] if result["deliveries"] else "unsent"
        )

        def share_kit(txn):
            # The claim row `complete` wrote for this invitation, found by its
            # fingerprint: an instructor invitation into the same room owes no
            # share kit and must not report the course's.
            txn.execute(
                """SELECT notice_sent_at_ms, notice_attempts FROM pangea_course_claim
                WHERE room_id = ? AND admin_code_sha256 = ?""",
                (row["room_id"], "invitation:" + invitation_id),
            )
            return txn.fetchone()

        # When the mail server took the share kit, and how many sends were started:
        # more than one means an earlier send failed or timed out, and one that timed
        # out may still have arrived. Only a claimed course has one, revoked since or
        # not, and its claim row's table exists because completing the claim wrote to
        # it.
        sent = None
        if result["kind"] == "course" and result["completed_at_ms"] is not None:
            sent = await self.db.runInteraction(
                "pangea_invitation_share_kit", share_kit
            )
        result["share_kit_sent_at_ms"], result["share_kit_attempts"] = sent or (None, 0)
        return result

    async def teacher_invitations(self, room_id):
        """A course's waiting teacher invitations that its admins made on the
        dashboard, oldest first: id, address, who invited, when, and the send
        time while one is set. Only course admins read this."""
        await self.ensure()

        def select(txn):
            txn.execute(
                "SELECT invitation_id, requested_email, operator_id, created_at_ms,"
                " send_at_ms, specification FROM pangea_course_invitation"
                " WHERE room_id = ? AND status = 'prepared' AND requested_email IS NOT NULL"
                " ORDER BY created_at_ms, invitation_id",
                (room_id,),
            )
            return txn.fetchall()

        rows = await self.db.runInteraction("pangea_teacher_invitations", select)
        return [
            {
                "invitation_id": ident,
                "email": email,
                "invited_by": operator,
                "created_at_ms": created,
                "send_at_ms": send_at,
            }
            for ident, email, operator, created, send_at, spec in rows
            if invitation_source({"specification": json.loads(spec)})
            == DASHBOARD_SOURCE
        ]

    async def open_instructor_addresses(self, room_id):
        """The addresses of every open instructor invitation into this course,
        whoever made it (the team or a course admin on the dashboard): waiting
        or being claimed. Addresses as stored, so a caller canonicalises before
        comparing. Only course admins' invite route reads this."""
        await self.ensure()

        def select(txn):
            txn.execute(
                "SELECT requested_email, specification FROM pangea_course_invitation"
                " WHERE room_id = ? AND status IN ('prepared', 'provisioning')"
                " AND requested_email IS NOT NULL",
                (room_id,),
            )
            return txn.fetchall()

        rows = await self.db.runInteraction("pangea_open_instructor_addresses", select)
        return [
            email
            for email, spec in rows
            if invitation_kind({"specification": json.loads(spec)}) == "instructor"
        ]

    async def take_due_teacher_invitation(self, now):
        """The oldest teacher invitation whose send time has come, taken out of
        the due set before its email so it is never emailed twice; None when
        none is due. Revoked or claimed ones are never due."""
        await self.ensure()

        def take(txn):
            txn.execute(
                "SELECT invitation_id, send_at_ms FROM pangea_course_invitation"
                " WHERE status = 'prepared' AND send_at_ms IS NOT NULL AND send_at_ms <= ?"
                " ORDER BY send_at_ms, invitation_id LIMIT 1",
                (now,),
            )
            found = txn.fetchone()
            if found is None:
                return None
            txn.execute(
                "UPDATE pangea_course_invitation SET send_at_ms = NULL"
                " WHERE invitation_id = ? AND status = 'prepared' AND send_at_ms = ?",
                found,
            )
            # Another process took it first: nothing to send this time round.
            return found[0] if txn.rowcount == 1 else False

        while True:
            taken = await self.db.runInteraction("pangea_teacher_invitation_due", take)
            if taken is not False:
                return taken

    async def operator_of(self, invitation_id):
        """Who prepared the invitation (for a teacher invitation, the inviting
        course admin), or None."""
        await self.ensure()

        def select(txn):
            txn.execute(
                "SELECT operator_id FROM pangea_course_invitation WHERE invitation_id = ?",
                (invitation_id,),
            )
            found = txn.fetchone()
            return found[0] if found else None

        return await self.db.runInteraction("pangea_invitation_operator", select)

    async def revoke_teacher_invitation(self, invitation_id, room_id):
        """Withdraw a waiting dashboard teacher invitation of this course. False
        when there is none: another course's, already claimed or withdrawn, or
        one the team made."""
        await self.ensure()

        def update(txn):
            txn.execute(
                "SELECT specification FROM pangea_course_invitation"
                " WHERE invitation_id = ? AND room_id = ? AND status = 'prepared'",
                (invitation_id, room_id),
            )
            found = txn.fetchone()
            if found is None or (
                invitation_source({"specification": json.loads(found[0])})
                != DASHBOARD_SOURCE
            ):
                return False
            txn.execute(
                "UPDATE pangea_course_invitation SET status = 'revoked',"
                " claim_code = NULL, send_at_ms = NULL"
                " WHERE invitation_id = ? AND status = 'prepared'",
                (invitation_id,),
            )
            return txn.rowcount == 1

        return await self.db.runInteraction("pangea_teacher_invitation_revoke", update)

    async def revoke(self, invitation_id):
        await self.ensure()

        def update(txn):
            txn.execute(
                "UPDATE pangea_course_invitation SET status = 'revoked', claim_code = NULL WHERE invitation_id = ?",
                (invitation_id,),
            )
            if txn.rowcount != 1:
                raise SynapseError(404, "Invitation not found")

        await self.db.runInteraction("pangea_invitation_revoke", update)
