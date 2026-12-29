import io
import json
import os
import tempfile
import unittest
import unittest.mock
import zipfile
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from synapse.api.errors import StoreError
from twisted.internet import defer
from twisted.internet.task import Clock
from twisted.web.iweb import IBodyProducer
from zope.interface.verify import verifyObject

import synapse_pangea_chat.export_user_data.export_user_data as export_module
from synapse_pangea_chat.config import PangeaChatConfig
from synapse_pangea_chat.export_user_data.export_user_data import (
    MAX_SCHEDULE_ATTEMPTS,
    ExportUserData,
    JsonExfiltrationWriter,
    _background_process_args,
    _BytesProducer,
    _looping_call_interval_seconds,
    _media_type_to_ext,
)
from synapse_pangea_chat.user_schedule import UserScheduleStore
from tests.mock_cms_server import _parse_multipart_export_body
from tests.moderation_doubles import DbPoolDouble

LOGGER_NAME = "synapse.module.synapse_pangea_chat.export_user_data"


def _make_handler() -> ExportUserData:
    api = MagicMock()
    api._hs.hostname = "my.domain.name"
    clock = MagicMock()
    clock.time_msec.return_value = 1_000_000
    api._hs.get_clock.return_value = clock
    handler = ExportUserData(api, PangeaChatConfig(), MagicMock())
    handler._schedule = AsyncMock()
    handler._export_user_now = AsyncMock()  # type: ignore[method-assign]
    return handler


def _schedule(
    user_id: str = "@ghost:my.domain.name",
    requested_by: str = "@requester:my.domain.name",
    attempts: int = 0,
) -> dict:
    return {
        "user_id": user_id,
        "requested_by": requested_by,
        "requested_by_admin": False,
        "attempts": attempts,
    }


class TestJsonExfiltrationWriter(unittest.TestCase):
    def setUp(self):
        self.writer = JsonExfiltrationWriter()

    def test_write_events(self):
        # spec'd: a real EventBase has no .event attribute, and the writer's
        # FilteredEvent unwrap must not trip over a mock's phantom one.
        event = MagicMock(spec=["get_pdu_json"])
        event.get_pdu_json.return_value = {"type": "m.room.message", "content": {}}
        self.writer.write_events("!room:example.com", [event])
        result = self.writer.finished()
        self.assertEqual(len(result["rooms"]["!room:example.com"]["events"]), 1)
        self.assertEqual(
            result["rooms"]["!room:example.com"]["events"][0]["type"],
            "m.room.message",
        )

    def test_write_events_unwraps_filtered_event_wrappers(self):
        # Synapse >=1.150 passes FilteredEvent (event + membership annotation)
        # instead of EventBase; the writer must export the inner event's PDU.
        inner = MagicMock(spec=["get_pdu_json"])
        inner.get_pdu_json.return_value = {"type": "m.room.message", "content": {}}
        wrapper = SimpleNamespace(event=inner, membership="join")
        self.writer.write_events("!room:example.com", [wrapper])
        result = self.writer.finished()
        self.assertEqual(
            result["rooms"]["!room:example.com"]["events"],
            [{"type": "m.room.message", "content": {}}],
        )

    def test_write_events_multiple_rooms(self):
        event1 = MagicMock(spec=["get_pdu_json"])
        event1.get_pdu_json.return_value = {"room": "1"}
        event2 = MagicMock(spec=["get_pdu_json"])
        event2.get_pdu_json.return_value = {"room": "2"}
        self.writer.write_events("!a:x", [event1])
        self.writer.write_events("!b:x", [event2])
        result = self.writer.finished()
        self.assertIn("!a:x", result["rooms"])
        self.assertIn("!b:x", result["rooms"])

    def test_write_state(self):
        state_event = MagicMock()
        state_event.get_pdu_json.return_value = {"type": "m.room.name"}
        self.writer.write_state("!r:x", "$ev1", {("m.room.name", ""): state_event})
        result = self.writer.finished()
        self.assertIn("$ev1", result["rooms"]["!r:x"]["state"])

    def test_write_invite(self):
        event = MagicMock()
        event.get_pdu_json.return_value = {"type": "m.room.member"}
        self.writer.write_invite("!r:x", event, {})
        result = self.writer.finished()
        self.assertEqual(len(result["rooms"]["!r:x"]["events"]), 1)
        self.assertIn("invite_state", result["rooms"]["!r:x"])

    def test_write_knock(self):
        event = MagicMock()
        event.get_pdu_json.return_value = {"type": "m.room.member"}
        self.writer.write_knock("!r:x", event, {})
        result = self.writer.finished()
        self.assertEqual(len(result["rooms"]["!r:x"]["events"]), 1)
        self.assertIn("knock_state", result["rooms"]["!r:x"])

    def test_write_profile(self):
        self.writer.write_profile({"displayname": "Alice"})
        result = self.writer.finished()
        self.assertEqual(result["user_data"]["profile"]["displayname"], "Alice")

    def test_write_devices(self):
        self.writer.write_devices([{"device_id": "ABC"}])
        result = self.writer.finished()
        self.assertEqual(len(result["user_data"]["devices"]), 1)

    def test_write_connections(self):
        self.writer.write_connections([{"ip": "1.2.3.4"}])
        result = self.writer.finished()
        self.assertEqual(len(result["user_data"]["connections"]), 1)

    def test_write_account_data(self):
        self.writer.write_account_data("global", {"theme": {"content": "dark"}})
        result = self.writer.finished()
        self.assertIn("global", result["user_data"]["account_data"])

    def test_write_media_id(self):
        self.writer.write_media_id("abc123", {"media_type": "image/png"})
        result = self.writer.finished()
        self.assertEqual(len(result["media_ids"]), 1)
        self.assertEqual(result["media_ids"][0]["media_id"], "abc123")

    def test_finished_returns_complete_structure(self):
        result = self.writer.finished()
        self.assertIn("rooms", result)
        self.assertIn("user_data", result)
        self.assertIn("media_ids", result)
        self.assertIn("profile", result["user_data"])
        self.assertIn("devices", result["user_data"])
        self.assertIn("connections", result["user_data"])
        self.assertIn("account_data", result["user_data"])


class TestMediaTypeToExt(unittest.TestCase):
    def test_known_types(self):
        self.assertEqual(_media_type_to_ext("image/jpeg"), ".jpg")
        self.assertEqual(_media_type_to_ext("image/png"), ".png")
        self.assertEqual(_media_type_to_ext("video/mp4"), ".mp4")
        self.assertEqual(_media_type_to_ext("application/pdf"), ".pdf")

    def test_unknown_type(self):
        self.assertEqual(_media_type_to_ext("application/x-custom"), "")


class TestMultipartCmsUploadContract(unittest.TestCase):
    def test_looping_call_interval_behaves_like_ms_int_and_duration(self):
        interval = _looping_call_interval_seconds(60)

        self.assertIsInstance(interval, int)
        self.assertEqual(interval, 60000)
        self.assertEqual(interval.as_millis(), 60000)
        self.assertEqual(interval.as_secs(), 60)

    def test_background_process_args_include_server_name_when_supported(self):
        homeserver = MagicMock()
        homeserver.hostname = "my.domain.name"

        original = export_module._RUN_AS_BG_SUPPORTS_SERVER_NAME
        export_module._RUN_AS_BG_SUPPORTS_SERVER_NAME = True
        try:
            self.assertEqual(
                _background_process_args(homeserver, "desc", MagicMock()),
                ("desc", "my.domain.name", unittest.mock.ANY),
            )
        finally:
            export_module._RUN_AS_BG_SUPPORTS_SERVER_NAME = original

    def test_background_process_args_omit_server_name_when_not_supported(self):
        homeserver = MagicMock()
        homeserver.hostname = "my.domain.name"

        original = export_module._RUN_AS_BG_SUPPORTS_SERVER_NAME
        export_module._RUN_AS_BG_SUPPORTS_SERVER_NAME = False
        try:
            self.assertEqual(
                _background_process_args(homeserver, "desc", MagicMock()),
                ("desc", unittest.mock.ANY),
            )
        finally:
            export_module._RUN_AS_BG_SUPPORTS_SERVER_NAME = original

    def test_build_multipart_form_body_matches_mock_cms_parser(self):
        resource = ExportUserData.__new__(ExportUserData)

        multipart_body = resource._build_multipart_form_body(
            boundary=b"----PangeaExportBoundary",
            fields=[
                (
                    b"_payload",
                    b'{"user":"matrix-user-1","status":"complete","requestedAt":"2026-03-20T00:00:00Z"}',
                )
            ],
            files=[
                {
                    "field_name": b"file",
                    "filename": b"export_wilsonle_staging.pangea.chat.zip",
                    "content_type": b"application/zip",
                    "body": b"zip-bytes",
                }
            ],
        )

        parsed = _parse_multipart_export_body(multipart_body)

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["payload"]["user"], "matrix-user-1")
        self.assertEqual(parsed["payload"]["status"], "complete")
        self.assertEqual(
            parsed["filename"],
            "export_wilsonle_staging.pangea.chat.zip",
        )

    def test_mock_cms_parser_rejects_metadata_only_create(self):
        parsed = _parse_multipart_export_body(
            b"------PangeaExportBoundary\r\n"
            b'Content-Disposition: form-data; name="_payload"\r\n\r\n'
            b'{"user":"matrix-user-1"}\r\n'
            b"------PangeaExportBoundary--\r\n"
        )

        self.assertIsNone(parsed)


class TestProcessScheduledExportsRetries(unittest.IsolatedAsyncioTestCase):
    async def test_success_does_not_reschedule(self):
        handler = _make_handler()
        handler._schedule.claim_due = AsyncMock(return_value=[_schedule()])

        await handler._process_scheduled_exports()

        handler._export_user_now.assert_awaited_once()
        handler._schedule.upsert.assert_not_awaited()

    async def test_transient_failure_reschedules_with_incremented_attempts(self):
        handler = _make_handler()
        handler._schedule.claim_due = AsyncMock(return_value=[_schedule(attempts=1)])
        handler._export_user_now = AsyncMock(side_effect=RuntimeError("boom"))

        await handler._process_scheduled_exports()

        handler._schedule.upsert.assert_awaited_once()
        kwargs = handler._schedule.upsert.await_args.kwargs
        self.assertEqual(kwargs["user_id"], "@ghost:my.domain.name")
        self.assertEqual(kwargs["attempts"], 2)

    async def test_transient_failure_preserves_original_requester(self):
        handler = _make_handler()
        handler._schedule.claim_due = AsyncMock(return_value=[_schedule()])
        handler._export_user_now = AsyncMock(side_effect=RuntimeError("boom"))

        await handler._process_scheduled_exports()

        kwargs = handler._schedule.upsert.await_args.kwargs
        self.assertEqual(kwargs["requested_by"], "@requester:my.domain.name")

    async def test_transient_failure_stops_after_max_attempts(self):
        handler = _make_handler()
        handler._schedule.claim_due = AsyncMock(
            return_value=[_schedule(attempts=MAX_SCHEDULE_ATTEMPTS - 1)]
        )
        handler._export_user_now = AsyncMock(side_effect=RuntimeError("boom"))

        with self.assertLogs(LOGGER_NAME, level="ERROR") as logs:
            await handler._process_scheduled_exports()

        handler._schedule.upsert.assert_not_awaited()
        self.assertTrue(any("giving up" in line for line in logs.output))
        self.assertTrue(any("@ghost:my.domain.name" in line for line in logs.output))

    async def test_user_not_found_fails_terminally_on_first_attempt(self):
        handler = _make_handler()
        handler._schedule.claim_due = AsyncMock(return_value=[_schedule(attempts=0)])
        handler._export_user_now = AsyncMock(
            side_effect=StoreError(404, "No row found (users)")
        )

        with self.assertLogs(LOGGER_NAME, level="ERROR") as logs:
            await handler._process_scheduled_exports()

        handler._schedule.upsert.assert_not_awaited()
        self.assertTrue(any("giving up" in line for line in logs.output))

    async def test_missing_attempts_defaults_to_zero(self):
        handler = _make_handler()
        schedule = _schedule()
        del schedule["attempts"]
        handler._schedule.claim_due = AsyncMock(return_value=[schedule])
        handler._export_user_now = AsyncMock(side_effect=RuntimeError("boom"))

        await handler._process_scheduled_exports()

        kwargs = handler._schedule.upsert.await_args.kwargs
        self.assertEqual(kwargs["attempts"], 1)

    async def test_failure_on_one_schedule_does_not_block_others(self):
        handler = _make_handler()
        failing = _schedule(user_id="@ghost:my.domain.name")
        succeeding = _schedule(user_id="@alive:my.domain.name")
        handler._schedule.claim_due = AsyncMock(return_value=[failing, succeeding])
        handler._export_user_now = AsyncMock(side_effect=[RuntimeError("boom"), None])

        await handler._process_scheduled_exports()

        self.assertEqual(handler._export_user_now.await_count, 2)


class TestForceAgainstTheBackgroundJob(unittest.IsolatedAsyncioTestCase):
    """A forced export and the background job share the real schedule store, as
    two Synapse processes do."""

    USER = "@student:my.domain.name"

    async def asyncSetUp(self) -> None:
        self.handler = _make_handler()
        api: Any = self.handler._api
        api._hs.is_mine_id.return_value = True
        api.is_user_admin = AsyncMock(return_value=True)
        requester = MagicMock()
        requester.user.to_string.return_value = "@admin:my.domain.name"
        self.handler._auth = MagicMock()
        self.handler._auth.get_user_by_req = AsyncMock(return_value=requester)

        db = DbPoolDouble()
        # The table as `ensure_table` leaves it. SQLite cannot run its
        # `ADD COLUMN IF NOT EXISTS`.
        db.connection.execute("""
            CREATE TABLE pangea_export_user_data_schedule (
                user_id TEXT PRIMARY KEY,
                execute_at_ms BIGINT NOT NULL,
                requested_at_ms BIGINT NOT NULL,
                requested_by TEXT NOT NULL,
                requested_by_admin BOOLEAN NOT NULL DEFAULT FALSE,
                attempts INTEGER NOT NULL DEFAULT 0
            )
            """)
        self.db = db
        self.clock = MagicMock()
        self.clock.time_msec.return_value = 900_000
        self.store = UserScheduleStore(db, self.clock, "pangea_export_user_data")
        self.store._table_ready = True
        self.handler._schedule = self.store
        await self.store.upsert(
            user_id=self.USER,
            execute_at_ms=900_000,
            requested_by=self.USER,
            requested_by_admin=False,
            attempts=2,
        )
        # Later than the request, so a row written anew shows.
        self.clock.time_msec.return_value = 1_000_000

    def _rows(self) -> list:
        return self.db.connection.execute(
            "SELECT * FROM pangea_export_user_data_schedule"
        ).fetchall()

    async def _force(self) -> tuple[int, dict]:
        with (
            patch.object(export_module, "is_rate_limited", return_value=False),
            patch.object(
                export_module,
                "extract_body_json",
                AsyncMock(return_value={"action": "force", "user_id": self.USER}),
            ),
            patch.object(export_module, "respond_with_json") as respond,
        ):
            await self.handler._async_render_POST(MagicMock())
        respond.assert_called_once()
        return respond.call_args.args[1], respond.call_args.args[2]

    async def test_the_background_job_does_not_repeat_a_running_forced_export(
        self,
    ) -> None:
        exported: list[str] = []

        async def export(user_id: str) -> None:
            exported.append(user_id)
            if len(exported) == 1:
                await self.handler._process_scheduled_exports()

        self.handler._export_user_now = export  # type: ignore[method-assign]

        code, body = await self._force()

        self.assertEqual((code, body["message"]), (200, "Export completed"))
        self.assertEqual(exported, [self.USER])
        self.assertEqual(self._rows(), [])

    async def test_a_failed_forced_export_puts_the_schedule_back(self) -> None:
        before = self._rows()
        self.handler._export_user_now = AsyncMock(  # type: ignore[method-assign]
            side_effect=RuntimeError("boom")
        )

        with self.assertLogs(LOGGER_NAME, "ERROR"):
            code, _ = await self._force()

        self.assertEqual(code, 500)
        self.assertEqual(self._rows(), before)

    async def test_a_newer_schedule_is_kept_when_a_forced_export_fails(self) -> None:
        async def export(user_id: str) -> None:
            await self.store.upsert(
                user_id=user_id,
                execute_at_ms=1_000_000,
                requested_by=user_id,
                requested_by_admin=False,
            )
            raise RuntimeError("boom")

        self.handler._export_user_now = export  # type: ignore[method-assign]

        with self.assertLogs(LOGGER_NAME, "ERROR"):
            await self._force()

        self.assertEqual(
            self._rows(), [(self.USER, 1_000_000, 1_000_000, self.USER, 0, 0)]
        )

    async def test_force_without_a_schedule_exports_nothing(self) -> None:
        await self.store.delete(self.USER)
        export = AsyncMock()
        self.handler._export_user_now = export  # type: ignore[method-assign]

        code, _ = await self._force()

        self.assertEqual(code, 400)
        export.assert_not_awaited()


class TestCmsUploadDeadline(unittest.TestCase):
    def test_a_cms_that_never_answers_ends_the_upload(self):
        clock = Clock()
        resource = ExportUserData.__new__(ExportUserData)
        resource._api = MagicMock()
        resource._api._hs.get_reactor.return_value = clock
        resource._cms_resolve_matrix_user_id = AsyncMock(return_value="1")
        agent = MagicMock()
        agent.request.return_value = defer.Deferred()
        failures: list[Any] = []

        with unittest.mock.patch("twisted.web.client.Agent", return_value=agent):
            upload = defer.ensureDeferred(
                resource._cms_create_export_record(
                    "@a:test", b"zip", "http://cms.test", "key"
                )
            )
            upload.addErrback(failures.append)
            clock.advance(export_module.CMS_UPLOAD_TIMEOUT_SECONDS - 1)
            self.assertEqual(failures, [])
            clock.advance(2)

        self.assertIsInstance(failures[0].value, defer.TimeoutError)


class TestBytesProducerContract(unittest.TestCase):
    def test_declares_and_implements_the_http_body_contract(self):
        body = b"export payload"
        producer = _BytesProducer(body)
        self.assertTrue(verifyObject(IBodyProducer, producer))
        self.assertEqual(producer.length, len(body))
        consumer = SimpleNamespace(write=MagicMock())
        finished = producer.startProducing(consumer)
        consumer.write.assert_called_once_with(body)
        self.assertTrue(finished.called)


class TestMediaInExport(unittest.IsolatedAsyncioTestCase):
    """The export carries the person's files, and says which it could not read."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.store = os.path.join(self.dir, "real-store")

    def _handler(self) -> ExportUserData:
        """A handler on a process that does not load the media repository, as
        Synapse's main process does not when a worker serves media."""
        config_file = os.path.join(self.dir, "homeserver.yaml")
        with open(config_file, "w") as f:
            json.dump(
                {
                    "server_name": "my.domain.name",
                    "report_stats": False,
                    "enable_media_repo": False,
                    "media_store_path": self.store,
                },
                f,
            )
        api = MagicMock()
        api._hs.hostname = "my.domain.name"
        api._hs.config.media = SimpleNamespace(can_load_media_repo=False)
        api._hs.config.config_files = [config_file]

        async def defer_to_thread(f: Any, *args: Any) -> Any:
            return f(*args)

        api.defer_to_thread = defer_to_thread
        return ExportUserData(api, PangeaChatConfig(), MagicMock())

    def _media(self, handler: ExportUserData, **lengths: Any) -> dict:
        """Media rows with these recorded lengths; None is an upload never sent."""
        handler._datastores.main.get_local_media = AsyncMock(  # type: ignore[method-assign]
            side_effect=lambda media_id: SimpleNamespace(
                media_type="image/png",
                upload_name=None,
                media_length=lengths[media_id],
            )
        )
        return {"media_ids": [{"media_id": m, "metadata": {}} for m in lengths]}

    def _write_file(self, media_id: str, body: bytes) -> None:
        path = os.path.join(
            self.store, "local_content", media_id[:2], media_id[2:4], media_id[4:]
        )
        os.makedirs(os.path.dirname(path))
        with open(path, "wb") as f:
            f.write(body)

    async def test_files_are_read_from_the_configured_store(self) -> None:
        self._write_file("aabbcc", b"picture")
        handler = self._handler()
        with patch.object(export_module, "capture_message") as capture:
            zipped = await handler._build_export_zip(
                "@a:my.domain.name", self._media(handler, aabbcc=7)
            )
        with zipfile.ZipFile(io.BytesIO(zipped)) as zf:
            self.assertEqual(zf.read("media/aabbcc/file.png"), b"picture")
            data = json.loads(zf.read("user_data.json"))
        self.assertEqual(data["media_not_included"], [])
        capture.assert_not_called()

    async def test_a_missing_file_is_listed_and_reported(self) -> None:
        self._write_file("aabbcc", b"picture")
        handler = self._handler()
        with (
            patch.object(export_module, "capture_message") as capture,
            self.assertLogs(LOGGER_NAME, "WARNING"),
        ):
            zipped = await handler._build_export_zip(
                "@a:my.domain.name", self._media(handler, aabbcc=7, ddeeff=9)
            )
        with zipfile.ZipFile(io.BytesIO(zipped)) as zf:
            self.assertEqual(zf.read("media/aabbcc/file.png"), b"picture")
            data = json.loads(zf.read("user_data.json"))
        self.assertEqual(data["media_not_included"], ["ddeeff"])
        capture.assert_called_once()
        self.assertEqual(
            capture.call_args.kwargs["context"], {"missing": 1, "media": 2}
        )
        # No user id or media id in the report.
        self.assertNotIn("@a:", str(capture.call_args))
        self.assertNotIn("ddeeff", str(capture.call_args))

    async def test_an_upload_never_sent_is_not_a_missing_file(self) -> None:
        handler = self._handler()
        with patch.object(export_module, "capture_message") as capture:
            zipped = await handler._build_export_zip(
                "@a:my.domain.name", self._media(handler, ddeeff=None)
            )
        with zipfile.ZipFile(io.BytesIO(zipped)) as zf:
            data = json.loads(zf.read("user_data.json"))
        self.assertEqual(data["media_not_included"], [])
        capture.assert_not_called()

    async def test_a_failed_cms_upload_is_reported_without_the_user(self) -> None:
        handler = self._handler()
        handler._cms_create_export_record = AsyncMock(  # type: ignore[method-assign]
            side_effect=RuntimeError("no user @a:my.domain.name")
        )
        with (
            patch.object(export_module, "capture_message") as capture,
            self.assertLogs(LOGGER_NAME, "WARNING"),
        ):
            await handler._upload_to_cms("@a:my.domain.name", b"zip")
        capture.assert_called_once()
        self.assertNotIn("@a:", str(capture.call_args))
