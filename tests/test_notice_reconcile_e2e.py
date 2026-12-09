"""Reconciling scheduled notices left unfinished (#441), against a real
Synapse on PostgreSQL: a dry run changes nothing, a real run finishes the
record the CMS refused and settles an old claim only on the operator's word."""

import json
import time
import uuid

import psycopg2
import requests

from .base_e2e import BaseSynapseE2ETest
from .mock_cms_server import MockCmsServer
from .test_notice_delivery_e2e import MODULE_CONFIG

PATH = "/_synapse/client/pangea/v1/reconcile_notices"
DAY_MS = 24 * 60 * 60 * 1000


class TestReconcileNoticesE2E(BaseSynapseE2ETest):
    cms: MockCmsServer
    cms_url: str

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.cms = MockCmsServer()
        cls.cms_url = cls.cms.start()
        cls.addClassCleanup(cls.cms.stop)

    async def _homeserver(self):
        await self.homeserver(
            module_config={
                **MODULE_CONFIG,
                "cms_base_url": self.cms_url,
                "cms_service_api_key": "e2e-module-cms-key",
            }
        )

    def _post(self, token, body, status=200):
        response = requests.post(
            f"{self.server_url}{PATH}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(
            response.status_code,
            status,
            response.text + "\n" + "\n".join(self.server_log()[-60:]),
        )
        return response.json()

    def _row(self, run_id, user_id):
        record_id = f"row-{uuid.uuid4().hex[:8]}"
        self.cms.seed_notification_log_row(
            {
                "id": record_id,
                "createdAt": "2026-01-01T00:00:00.000Z",
                "decision_key": json.dumps([run_id, user_id], separators=(",", ":")),
                "decision": {
                    "outcome": "send",
                    "category": "activity_nudges",
                    "variant": "open_session",
                    "copy_key": "open_session.v1",
                    "channel": "none",
                    "notice_room_id": "!dm:test",
                    "delivery": {"status": "pending"},
                },
            }
        )
        return record_id

    def _unfinished(
        self, schedule_id, run_id, user_id, due_ms, result=None, room_id="!dm:test"
    ):
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO pangea_notice_schedule VALUES "
                "(%s, %s, 'f', %s, 'pending_reconciliation', %s, %s)",
                (
                    schedule_id,
                    json.dumps([run_id, user_id], separators=(",", ":")),
                    due_ms,
                    None if result else json.dumps({"notice_room_id": room_id}),
                    json.dumps(result) if result else None,
                ),
            )
        conn.close()

    def _status(self, schedule_id):
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT status, payload FROM pangea_notice_schedule "
                "WHERE schedule_id = %s",
                (schedule_id,),
            )
            found = cur.fetchone()
        conn.close()
        return found

    async def test_dry_run_then_real_run(self):
        await self._homeserver()
        _, admin = await self.new_user("admin", admin=True)
        user_id, user = await self.new_user("alice")
        self._post(user, {}, status=403)
        # The first call creates the table on a fresh server.
        self._post(admin, {})

        now_ms = int(time.time() * 1000)
        old_ms = now_ms - 40 * DAY_MS
        tag = uuid.uuid4().hex[:8]
        refused = self._row(f"run-a-{tag}", user_id)
        self._unfinished(
            f"a-{tag}",
            f"run-a-{tag}",
            user_id,
            old_ms,
            {
                "user_id": user_id,
                "category": "activity_nudges",
                "channel": "none",
                "reason": "bot_already_chosen",
                "push": None,
                "email": None,
                "push_rule_installed": False,
                "notification_log_id": refused,
                "log_status": "pending_reconciliation",
            },
        )
        room_id = await self.create_private_room(user)
        hung = self._row(f"run-b-{tag}", user_id)
        self._unfinished(
            f"b-{tag}", f"run-b-{tag}", user_id, old_ms + 1, room_id=room_id
        )
        # A claim whose room is gone cannot be shown unsent.
        gone = self._row(f"run-c-{tag}", user_id)
        self._unfinished(
            f"c-{tag}", f"run-c-{tag}", user_id, old_ms + 2, room_id="!gone:test"
        )
        cutoff = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime((old_ms + 3) / 1000 + 1)
        )
        options = {
            "never_sent_before": cutoff,
            "reason": "Claimed before the fix (#336)",
        }

        dry = self._post(admin, options)
        self.assertTrue(dry["dry_run"])
        self.assertEqual((dry["finished"], dry["settled_never_sent"]), (1, 1))
        self.assertEqual(self.cms.notification_log_patches(), [])
        self.assertEqual(self._status(f"a-{tag}")[0], "pending_reconciliation")

        done = self._post(admin, {**options, "dry_run": False})
        self.assertEqual((done["finished"], done["settled_never_sent"]), (1, 1))
        finished = self.cms.notification_log_row(refused)["decision"]
        self.assertEqual(finished["delivery"]["status"], "complete")
        self.assertEqual(finished["no_send_reason"], "bot_already_chosen")
        settled = self.cms.notification_log_row(hung)["decision"]
        self.assertEqual(settled["delivery"]["status"], "failed")
        self.assertEqual(settled["no_send_reason"], "settled_failed_by_operator")
        self.assertEqual(self._status(f"a-{tag}"), ("complete", None))
        self.assertEqual(self._status(f"b-{tag}"), ("complete", None))
        self.assertEqual(done["left"], {"send_uncertain": 1})
        self.assertEqual(
            self.cms.notification_log_row(gone)["decision"]["delivery"]["status"],
            "pending",
        )
        self.assertEqual(self._status(f"c-{tag}")[0], "pending_reconciliation")

        again = self._post(admin, {**options, "dry_run": False})
        self.assertEqual((again["checked"], again["left"]), (1, {"send_uncertain": 1}))
