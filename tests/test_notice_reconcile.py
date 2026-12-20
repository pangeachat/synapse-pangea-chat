"""Reconciling scheduled notices left unfinished (#441): the record the CMS
refused is written from the result the schedule kept, a claim that never
finished is settled as never sent only on the operator's word, and nothing
else is touched."""

import asyncio
import copy
import json
import unittest
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, unquote

from synapse.http import RequestTimedOutError

from synapse_pangea_chat.notice_delivery.delivery_log import DeliveryLog
from synapse_pangea_chat.notice_delivery.reconcile import (
    SETTLE_MIN_AGE_MS,
    NoticeReconciler,
    ReconcileBusy,
    ReconcileNotices,
    parse_options,
)
from synapse_pangea_chat.notice_delivery.schedule import TABLE, NoticeSchedule
from tests.test_notice_delivery_unit import NOW_MS, _api, _config
from tests.test_notice_schedule import SQLPool

USER = "@alice:test"
DAY_MS = 24 * 60 * 60 * 1000
CUTOFF_MS = NOW_MS - 30 * DAY_MS


def key(run_id, user_id=USER):
    return json.dumps([run_id, user_id], separators=(",", ":"))


def skipped(record_id, reason="bot_already_chosen", **changes):
    """A scheduled notice's result as the module stored it when the CMS refused
    the record's last write: the outcome is known, the record is not written."""
    return {
        "user_id": USER,
        "category": "activity_nudges",
        "channel": "none",
        "reason": reason,
        "push": None,
        "email": None,
        "push_rule_installed": False,
        "notice_event_id": None,
        "notice_room_id": "!dm:test",
        "notification_log_id": record_id,
        "log_status": "pending_reconciliation",
        "duplicate": False,
        **changes,
    }


class FakeCMS:
    """The Notification_Log rows, answering ``DeliveryLog._request``."""

    def __init__(self):
        self.rows = {}
        self.calls = []
        self.refusal = None

    def reserve(
        self, record_id, run_id, status="pending", created_ms=CUTOFF_MS, **decision
    ):
        self.rows[record_id] = {
            "id": record_id,
            "createdAt": datetime.fromtimestamp(
                created_ms / 1000, timezone.utc
            ).isoformat(),
            "decision_key": json.dumps(
                [run_id, USER], separators=(",", ":"), ensure_ascii=False
            ),
            "subject": {"kind": "account", "subject_id": USER},
            "decision": {
                "outcome": "send",
                "category": "activity_nudges",
                "variant": "open_session",
                "copy_key": "open_session.v1",
                "channel": "none",
                "notice_event_id": None,
                "notice_room_id": "!dm:test",
                "no_send_reason": None,
                "email": {"tracked": None, "layout": None},
                "delivery": {"status": status},
                **decision,
            },
        }

    def patches(self):
        return [call for call in self.calls if call[0] == "PATCH"]

    async def request(self, method, suffix="", body=None, *, collection=""):
        self.calls.append((method, suffix, copy.deepcopy(body)))
        if method == "GET" and suffix.startswith("?"):
            query = parse_qs(suffix[1:])
            wanted = query["where[decision_key][equals]"][0]
            docs = [r for r in self.rows.values() if r["decision_key"] == wanted]
            return 200, {"docs": copy.deepcopy(docs[:1])}
        record_id = unquote(suffix[1:].split("?")[0])
        if method == "GET":
            row = self.rows.get(record_id)
            if row is None:
                return 404, {"errors": [{"message": "Not Found"}]}
            return 200, copy.deepcopy(row)
        if method == "PATCH":
            if self.refusal is not None:
                return self.refusal
            self.rows[record_id]["decision"] = copy.deepcopy(body["decision"])
            return 200, {"doc": copy.deepcopy(self.rows[record_id])}
        raise AssertionError(f"unexpected {method} {suffix}")


class ReconcileCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.api = _api()
        self.pool = SQLPool()
        self.addCleanup(self.pool.db.close)
        self.api._hs.get_datastores.return_value.main.db_pool = self.pool
        self.schedule = NoticeSchedule(self.api, AsyncMock())
        await self.schedule._ensure_table()
        # Synapse's own tables, which notice_posted reads.
        self.pool.db.executescript(
            "CREATE TABLE events (event_id TEXT, room_id TEXT, type TEXT);"
            "CREATE TABLE event_json (event_id TEXT, json TEXT);"
            "CREATE TABLE redactions (event_id TEXT, redacts TEXT);"
            "CREATE TABLE rooms (room_id TEXT);"
        )
        self.room("!dm:test")
        self.cms = FakeCMS()
        self.log = DeliveryLog(self.api, _config())
        self.log._request = self.cms.request
        self.reconciler = NoticeReconciler(
            self.schedule, self.log, self.api._hs.get_clock.return_value
        )

    def room(self, room_id):
        with self.pool.db:
            self.pool.db.execute("INSERT INTO rooms VALUES (?)", (room_id,))
            self.pool.db.execute(
                "INSERT INTO events VALUES (?, ?, 'm.room.create')",
                (f"$create{room_id}", room_id),
            )

    def notice(self, room_id, schedule_id=None, redacted=False):
        """A bot notice in ``room_id``, carrying ``schedule_id`` when given."""
        event_id = f"$n{len(self.pool.db.execute('SELECT 1 FROM events').fetchall())}"
        content = {"body": "Hi"}
        if schedule_id:
            content["pangea.schedule_id"] = schedule_id
        with self.pool.db:
            self.pool.db.execute(
                "INSERT INTO events VALUES (?, ?, 'p.room.notice')", (event_id, room_id)
            )
            self.pool.db.execute(
                "INSERT INTO event_json VALUES (?, ?)",
                (event_id, json.dumps({"content": content})),
            )
            if redacted:
                self.pool.db.execute(
                    "INSERT INTO redactions VALUES ('$r', ?)", (event_id,)
                )

    def unfinished(
        self,
        schedule_id,
        run_id,
        due_ms,
        result=None,
        payload='{"notice_room_id": "!dm:test"}',
    ):
        """A schedule left pending_reconciliation: with its result when it ran,
        or with no result and its payload kept when it never finished."""
        with self.pool.db:
            self.pool.db.execute(
                f"INSERT INTO {TABLE} VALUES (?, ?, ?, ?, 'pending_reconciliation', ?, ?)",
                (
                    schedule_id,
                    key(run_id),
                    "fingerprint",
                    due_ms,
                    None if result else payload,
                    json.dumps(result) if result else None,
                ),
            )

    def stored(self, schedule_id):
        status, payload, result = self.pool.db.execute(
            f"SELECT status, payload, result FROM {TABLE} WHERE schedule_id = ?",
            (schedule_id,),
        ).fetchone()
        return status, payload, json.loads(result) if result else None

    async def run_reconcile(self, **options):
        return await self.reconciler.run(**{"dry_run": False, "limit": 100, **options})


class TestFinishRefusedRecords(ReconcileCase):
    async def test_dry_run_reads_and_changes_nothing(self):
        self.cms.reserve("row-1", "run-1")
        self.unfinished("s1", "run-1", CUTOFF_MS, skipped("row-1"))
        self.unfinished("s2", "run-2", CUTOFF_MS)
        answer = await self.run_reconcile(dry_run=True)
        self.assertEqual(
            answer,
            {
                "dry_run": True,
                "checked": 2,
                "finished": 1,
                "already_finished": 0,
                "settled_never_sent": 0,
                "left": {"no_result": 1},
                "next": None,
            },
        )
        self.assertEqual(self.cms.patches(), [])
        self.assertEqual(self.stored("s1")[0], "pending_reconciliation")
        self.assertEqual(
            self.cms.rows["row-1"]["decision"]["delivery"]["status"], "pending"
        )

    async def test_writes_the_record_from_the_kept_result(self):
        self.cms.reserve("row-1", "run-1")
        self.unfinished("s1", "run-1", CUTOFF_MS, skipped("row-1"))
        answer = await self.run_reconcile()
        self.assertEqual(answer["finished"], 1)
        [(method, suffix, body)] = self.cms.patches()
        self.assertEqual(suffix, "/row-1")
        decision = body["decision"]
        self.assertEqual(decision["outcome"], "skip")
        self.assertEqual(decision["channel"], "none")
        self.assertEqual(decision["no_send_reason"], "bot_already_chosen")
        # The row's own notice fields stay as the reservation wrote them.
        self.assertEqual(decision["variant"], "open_session")
        self.assertEqual(decision["copy_key"], "open_session.v1")
        self.assertEqual(decision["notice_room_id"], "!dm:test")
        delivery = decision["delivery"]
        self.assertEqual(delivery["status"], "complete")
        self.assertEqual(delivery["response"]["reason"], "bot_already_chosen")
        self.assertIn("reconciled_at", delivery)
        # The CMS refuses any "@" in a delivery record (#414).
        self.assertNotIn("@", json.dumps(delivery))
        status, payload, result = self.stored("s1")
        self.assertEqual(status, "complete")
        self.assertIsNone(payload)
        self.assertEqual(result["log_status"], "complete")
        self.assertEqual(result["reason"], "bot_already_chosen")
        again = await self.run_reconcile()
        self.assertEqual(again["checked"], 0)
        self.assertEqual(len(self.cms.patches()), 1)

    async def test_a_sent_notice_is_recorded_as_sent_like_a_live_finish(self):
        self.cms.reserve("row-1", "run-1")
        result = skipped(
            "row-1",
            reason=None,
            channel="email",
            email={"sent": True, "reason": None},
        )
        self.unfinished("s1", "run-1", CUTOFF_MS, result)
        await self.run_reconcile()
        [(_, _, body)] = self.cms.patches()
        written = body["decision"]
        expected = DeliveryLog.finished(
            {
                field: self.cms.rows["row-1"]["decision"][field]
                for field in ("category", "variant", "copy_key")
            },
            result,
            "complete",
        )
        self.assertEqual(written["outcome"], "send")
        self.assertEqual(written["channel"], "email")
        self.assertIsNone(written["no_send_reason"])
        written["delivery"].pop("reconciled_at")
        self.assertEqual(written["delivery"], expected["delivery"])

    async def test_the_posted_notice_event_comes_from_the_result(self):
        self.cms.reserve("row-1", "run-1")
        self.unfinished(
            "s1",
            "run-1",
            CUTOFF_MS,
            skipped("row-1", notice_event_id="$posted:test", channel="in_app"),
        )
        await self.run_reconcile()
        [(_, _, body)] = self.cms.patches()
        self.assertEqual(body["decision"]["notice_event_id"], "$posted:test")
        self.assertEqual(body["decision"]["channel"], "in_app")

    async def test_a_row_of_another_schedule_is_not_written(self):
        self.cms.reserve("row-1", "another-run")
        self.unfinished("s1", "run-1", CUTOFF_MS, skipped("row-1"))
        answer = await self.run_reconcile()
        self.assertEqual(answer["left"], {"row_mismatch": 1})
        self.assertEqual(self.cms.patches(), [])

    async def test_a_record_already_complete_closes_only_the_schedule(self):
        # The CMS kept a write the module saw fail, e.g. on a timeout.
        self.cms.reserve("row-1", "run-1", status="complete")
        self.unfinished("s1", "run-1", CUTOFF_MS, skipped("row-1"))
        answer = await self.run_reconcile()
        self.assertEqual(answer["already_finished"], 1)
        self.assertEqual(self.cms.patches(), [])
        self.assertEqual(self.stored("s1")[0], "complete")

    async def test_records_not_as_expected_are_left_alone(self):
        self.cms.reserve("failed-row", "run-1", status="failed")
        self.unfinished("s1", "run-1", CUTOFF_MS, skipped("failed-row"))
        self.unfinished("s2", "run-2", CUTOFF_MS + 1, skipped("missing-row"))
        self.cms.reserve("other-row", "run-3", category="campaigns")
        self.unfinished("s3", "run-3", CUTOFF_MS + 2, skipped("other-row"))
        answer = await self.run_reconcile()
        self.assertEqual(
            answer["left"],
            {"row_mismatch": 1, "row_missing": 1, "row_not_pending": 1},
        )
        self.assertEqual(self.cms.patches(), [])
        for schedule_id in ("s1", "s2", "s3"):
            self.assertEqual(self.stored(schedule_id)[0], "pending_reconciliation")

    async def test_uncertain_sends_and_caller_rows_never_reach_the_cms(self):
        self.unfinished(
            "s1",
            "run-1",
            CUTOFF_MS,
            skipped("row-1", reason="push_failed_then_send_failed"),
        )
        with self.pool.db:
            self.pool.db.execute(
                f"INSERT INTO {TABLE} VALUES (?, ?, 'f', ?, 'pending_reconciliation', '{{}}', NULL)",
                ("s2", key("record:caller-row"), CUTOFF_MS),
            )
        self.unfinished(
            "s3", "run-3", CUTOFF_MS, skipped("row-3", log_status="complete")
        )
        answer = await self.run_reconcile(
            never_sent_before_ms=NOW_MS - DAY_MS, reason="hung before the fix"
        )
        self.assertEqual(
            answer["left"],
            {"caller_owned": 1, "send_uncertain": 1, "unexpected": 1},
        )
        self.assertEqual(self.cms.calls, [])

    async def test_a_refused_write_leaves_the_schedule_open(self):
        self.cms.reserve("row-1", "run-1")
        self.unfinished("s1", "run-1", CUTOFF_MS, skipped("row-1"))
        self.cms.refusal = (400, {"errors": [{"message": "Refused."}]})
        with self.assertLogs(
            "synapse.module.synapse_pangea_chat.notice_delivery.reconcile",
            level="WARNING",
        ):
            answer = await self.run_reconcile()
        self.assertEqual(answer["left"], {"cms_error": 1})
        self.assertEqual(answer["finished"], 0)
        self.assertEqual(self.stored("s1")[0], "pending_reconciliation")

    async def test_a_lost_connection_is_counted_and_the_run_goes_on(self):
        self.cms.reserve("row-1", "run-1")
        self.cms.reserve("row-2", "run-2")
        self.unfinished("s1", "run-1", CUTOFF_MS, skipped("row-1"))
        self.unfinished("s2", "run-2", CUTOFF_MS + 1, skipped("row-2"))
        request = self.log._request

        async def drops_the_first_write(method, suffix="", body=None, **kwargs):
            if method == "PATCH" and suffix == "/row-1":
                raise RequestTimedOutError("Timeout waiting for response")
            return await request(method, suffix, body, **kwargs)

        self.log._request = drops_the_first_write
        with self.assertLogs(
            "synapse.module.synapse_pangea_chat.notice_delivery.reconcile",
            level="WARNING",
        ):
            answer = await self.run_reconcile()
        self.assertEqual((answer["finished"], answer["left"]), (1, {"cms_error": 1}))
        self.assertEqual(self.stored("s1")[0], "pending_reconciliation")
        self.assertEqual(self.stored("s2")[0], "complete")


class TestSettleNeverSent(ReconcileCase):
    async def test_a_posted_or_unknowable_notice_is_not_settled(self):
        for index in range(4):
            self.cms.reserve(f"row-{index}", f"run-{index}")
            self.unfinished(f"s{index}", f"run-{index}", CUTOFF_MS - 10 + index)
        self.notice("!dm:test", "s0")
        self.room("!other:test")
        self.notice("!other:test", "s1")
        with self.pool.db:
            self.pool.db.execute(
                f"UPDATE {TABLE} SET payload = '{{}}' WHERE schedule_id = 's2'"
            )
        answer = await self.run_reconcile(
            never_sent_before_ms=CUTOFF_MS, reason="Claimed before the fix"
        )
        # s0's notice is in its room; s1's notice is in another room, so s1 is
        # settled; s2 names no room; s3 is settled.
        self.assertEqual(answer["settled_never_sent"], 2)
        self.assertEqual(answer["left"], {"notice_posted": 1, "send_uncertain": 1})
        self.assertEqual(self.stored("s0")[0], "pending_reconciliation")
        self.assertEqual(self.stored("s2")[0], "pending_reconciliation")

    async def test_a_deleted_or_purged_room_makes_it_unknowable(self):
        for index, room_id in enumerate(("!gone:test", "!purged:test")):
            self.cms.reserve(f"row-{index}", f"run-{index}")
            self.unfinished(
                f"s{index}",
                f"run-{index}",
                CUTOFF_MS - 10 + index,
                payload=json.dumps({"notice_room_id": room_id}),
            )
        with self.pool.db:
            # Purged history: the room row is left but its events are gone.
            self.pool.db.execute("INSERT INTO rooms VALUES ('!purged:test')")
        answer = await self.run_reconcile(
            never_sent_before_ms=CUTOFF_MS, reason="Claimed before the fix"
        )
        self.assertEqual(answer["left"], {"send_uncertain": 2})
        self.assertEqual(self.cms.patches(), [])

    async def test_a_redacted_notice_in_the_room_makes_it_unknowable(self):
        self.cms.reserve("row-1", "run-1")
        self.unfinished("s1", "run-1", CUTOFF_MS - 1)
        self.notice("!dm:test", redacted=True)
        answer = await self.run_reconcile(
            never_sent_before_ms=CUTOFF_MS, reason="Claimed before the fix"
        )
        self.assertEqual(answer["left"], {"send_uncertain": 1})
        self.assertEqual(self.cms.patches(), [])

    async def test_a_recent_reservation_is_not_settled_whatever_its_due_time(self):
        # Queued with a due time in the past and claimed just now.
        self.cms.reserve("row-1", "run-1", created_ms=NOW_MS - 60_000)
        self.unfinished("s1", "run-1", CUTOFF_MS - 1)
        answer = await self.run_reconcile(
            never_sent_before_ms=CUTOFF_MS, reason="Claimed before the fix"
        )
        self.assertEqual(answer["left"], {"recent_claim": 1})
        self.assertEqual(self.cms.patches(), [])

    async def test_a_settlement_whose_close_was_lost_is_closed(self):
        self.cms.reserve("row-1", "run-1")
        self.unfinished("s1", "run-1", CUTOFF_MS - 1)
        options = {"never_sent_before_ms": CUTOFF_MS, "reason": "Before the fix"}
        settle = self.schedule.settle
        self.schedule.settle = AsyncMock(side_effect=RuntimeError("db down"))
        with self.assertRaises(RuntimeError):
            await self.run_reconcile(**options)
        self.schedule.settle = settle
        self.assertEqual(self.stored("s1")[0], "pending_reconciliation")
        answer = await self.run_reconcile(**options)
        self.assertEqual(answer["already_finished"], 1)
        self.assertEqual(len(self.cms.patches()), 1)
        status, _, result = self.stored("s1")
        self.assertEqual(status, "complete")
        self.assertEqual(result["reason"], "settled_failed_by_operator")

    async def test_only_claims_due_before_the_cutoff_are_settled(self):
        self.cms.reserve("row-1", "run-1")
        self.cms.reserve("row-2", "run-2")
        self.unfinished("s1", "run-1", CUTOFF_MS - 1)
        self.unfinished("s2", "run-2", CUTOFF_MS)
        answer = await self.run_reconcile(
            never_sent_before_ms=CUTOFF_MS, reason="Claimed before the fix (#336)"
        )
        self.assertEqual(answer["settled_never_sent"], 1)
        self.assertEqual(answer["left"], {"no_result": 1})
        [(_, suffix, body)] = self.cms.patches()
        self.assertEqual(suffix, "/row-1")
        decision = body["decision"]
        self.assertEqual(decision["outcome"], "skip")
        self.assertEqual(decision["channel"], "none")
        self.assertEqual(decision["no_send_reason"], "settled_failed_by_operator")
        self.assertEqual(decision["variant"], "open_session")
        delivery = decision["delivery"]
        self.assertEqual(delivery["status"], "failed")
        self.assertEqual(delivery["settled_by"], "operator")
        self.assertEqual(delivery["reason"], "Claimed before the fix (#336)")
        status, payload, result = self.stored("s1")
        self.assertEqual(status, "complete")
        self.assertIsNone(payload)
        self.assertEqual(result["reason"], "settled_failed_by_operator")
        self.assertEqual(result["notification_log_id"], "row-1")
        self.assertEqual(self.stored("s2")[0], "pending_reconciliation")

    async def test_without_a_cutoff_no_claim_is_settled(self):
        self.cms.reserve("row-1", "run-1")
        self.unfinished("s1", "run-1", CUTOFF_MS - 1)
        answer = await self.run_reconcile()
        self.assertEqual(answer["left"], {"no_result": 1})
        self.assertEqual(self.cms.calls, [])

    async def test_a_claim_with_no_row_or_a_settled_row_is_left(self):
        self.cms.reserve("row-2", "run-2", status="failed")
        self.unfinished("s1", "run-1", CUTOFF_MS - 2)
        self.unfinished("s2", "run-2", CUTOFF_MS - 1)
        answer = await self.run_reconcile(
            never_sent_before_ms=CUTOFF_MS, reason="Claimed before the fix"
        )
        self.assertEqual(answer["left"], {"row_missing": 1, "row_not_pending": 1})
        self.assertEqual(self.cms.patches(), [])


class TestPaging(ReconcileCase):
    async def test_limit_caps_cms_reads_and_next_continues(self):
        for index in range(3):
            self.cms.reserve(f"row-{index}", f"run-{index}")
            self.unfinished(
                f"s{index}", f"run-{index}", CUTOFF_MS + index, skipped(f"row-{index}")
            )
        first = await self.run_reconcile(dry_run=True, limit=2)
        self.assertEqual(first["finished"], 2)
        self.assertEqual(first["next"], f"{CUTOFF_MS + 1}:s1")
        rest = await self.run_reconcile(
            dry_run=True, limit=2, after=(CUTOFF_MS + 1, "s1")
        )
        self.assertEqual(rest["finished"], 1)
        self.assertIsNone(rest["next"])

    async def test_a_second_run_in_the_same_process_is_refused(self):
        self.cms.reserve("row-1", "run-1")
        self.unfinished("s1", "run-1", CUTOFF_MS, skipped("row-1"))
        entered, release = asyncio.Event(), asyncio.Event()
        request = self.log._request

        async def slow(*args, **kwargs):
            entered.set()
            await release.wait()
            return await request(*args, **kwargs)

        self.log._request = slow
        first = asyncio.create_task(self.run_reconcile())
        await entered.wait()
        with self.assertRaises(ReconcileBusy):
            await self.run_reconcile()
        release.set()
        self.assertEqual((await first)["finished"], 1)


class TestOptions(unittest.TestCase):
    def test_defaults_are_a_dry_run(self):
        self.assertEqual(parse_options({}, NOW_MS), {"dry_run": True, "limit": 100})

    def test_cutoff_needs_a_day_and_a_reason(self):
        day_ago = datetime.fromtimestamp(
            (NOW_MS - SETTLE_MIN_AGE_MS) / 1000, timezone.utc
        ).isoformat()
        self.assertEqual(
            parse_options(
                {"never_sent_before": day_ago, "reason": " Hung (#336) "}, NOW_MS
            ),
            {
                "dry_run": True,
                "limit": 100,
                "never_sent_before_ms": NOW_MS - SETTLE_MIN_AGE_MS,
                "reason": "Hung (#336)",
            },
        )
        recent = datetime.fromtimestamp(NOW_MS / 1000, timezone.utc).isoformat()
        for body in (
            {"never_sent_before": recent, "reason": "x"},
            {"never_sent_before": day_ago},
            {"never_sent_before": day_ago, "reason": "ask alice@example.test"},
            {"never_sent_before": day_ago, "reason": " "},
            {"never_sent_before": "2026-11-05T00:00:00", "reason": "no timezone"},
            {"never_sent_before": "yesterday", "reason": "x"},
            {"reason": "no cutoff"},
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                parse_options(body, NOW_MS)

    def test_rejects_bad_fields(self):
        self.assertEqual(
            parse_options({"after": "123:abc-1", "limit": 5, "dry_run": False}, NOW_MS),
            {"dry_run": False, "limit": 5, "after": (123, "abc-1")},
        )
        for body in (
            {"dry_run": "false"},
            {"limit": 0},
            {"limit": 501},
            {"limit": True},
            {"after": "abc"},
            {"after": 5},
            {"after": "12:"},
            {"schedule_id": "s1"},
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                parse_options(body, NOW_MS)


class TestEndpoint(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = _api()
        self.api._hs.get_auth.return_value.get_user_by_req = AsyncMock(
            return_value=SimpleNamespace(
                user=SimpleNamespace(to_string=lambda: "@admin:test")
            )
        )
        self.resource = ReconcileNotices(self.api, _config(), MagicMock())
        self.resource.reconciler = MagicMock(run=AsyncMock(return_value={"checked": 0}))
        self.answers = []
        patcher = patch(
            "synapse_pangea_chat.notice_delivery.reconcile.respond_with_json",
            new=lambda request, code, body, send_cors: self.answers.append(
                (code, body)
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def post(self, body):
        request = SimpleNamespace(content=BytesIO(body))
        await self.resource._async_render_POST(request)
        return self.answers[-1]

    async def test_admin_gets_the_counts(self):
        code, body = await self.post(b'{"dry_run": true, "limit": 10}')
        self.assertEqual((code, body), (200, {"checked": 0}))
        self.resource.reconciler.run.assert_awaited_once_with(dry_run=True, limit=10)

    async def test_only_server_admins(self):
        self.api.is_user_admin.return_value = False
        self.assertEqual((await self.post(b"{}"))[0], 403)
        self.resource.reconciler.run.assert_not_awaited()

    async def test_bad_body_and_busy(self):
        self.assertEqual((await self.post(b"[1]"))[0], 400)
        self.assertEqual((await self.post(b"{nope"))[0], 400)
        self.resource.reconciler.run.side_effect = ReconcileBusy()
        self.assertEqual((await self.post(b"{}"))[0], 409)
