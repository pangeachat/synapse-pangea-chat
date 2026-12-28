from __future__ import annotations

import inspect
import io
import json
import logging
import os
import zipfile
from typing import TYPE_CHECKING, Any, Dict, Mapping, Sequence, cast
from urllib.parse import quote

from synapse.api.errors import (
    AuthError,
    InvalidClientCredentialsError,
    InvalidClientTokenError,
    MissingClientTokenError,
    SynapseError,
)
from synapse.config._base import read_config_files
from synapse.events import EventBase
from synapse.handlers.admin import ExfiltrationWriter
from synapse.http import server
from synapse.http.server import respond_with_json
from synapse.http.site import SynapseRequest
from synapse.logging.context import make_deferred_yieldable, run_in_background
from synapse.media.filepath import MediaFilePaths
from synapse.metrics.background_process_metrics import run_as_background_process
from synapse.module_api import ModuleApi
from synapse.types import JsonMapping, StateMap
from twisted.web.iweb import IBodyProducer
from twisted.web.resource import Resource
from zope.interface import implementer

from synapse_pangea_chat.cms_http import cms_request, service_headers
from synapse_pangea_chat.rate_limit import is_rate_limited
from synapse_pangea_chat.request_body import extract_body_json
from synapse_pangea_chat.scheduled_announcements.store import (
    ScheduledAnnouncementStore,
    announcement_view,
)
from synapse_pangea_chat.sentry_capture import capture_message
from synapse_pangea_chat.user_schedule import UserScheduleStore

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

logger = logging.getLogger("synapse.module.synapse_pangea_chat.export_user_data")

VALID_ACTIONS = {"schedule", "cancel", "force", "status"}
CMS_AUTH_COLLECTION = "service-users"
CMS_MAX_BODY_BYTES = 1_000_000
CMS_BODY_TIMEOUT_SECONDS = 30
# Generous: an export carries the person's uploaded media.
CMS_UPLOAD_TIMEOUT_SECONDS = 600

# A scheduled export is retried at most this many times before the schedule
# is dropped as terminally failed.
MAX_SCHEDULE_ATTEMPTS = 5

_RUN_AS_BG_SUPPORTS_SERVER_NAME = (
    "server_name" in inspect.signature(run_as_background_process).parameters
)


class _LoopingCallInterval(int):
    def as_secs(self) -> float:
        return int(self) / 1000

    def as_millis(self) -> int:
        return int(self)


def _looping_call_interval_seconds(interval_seconds: int) -> _LoopingCallInterval:
    # Synapse 1.124.0 expects looping_call intervals in ms integers. Newer
    # branches call as_secs()/as_millis() on the same value. This int subclass
    # satisfies both contracts without importing newer Duration helpers.
    return _LoopingCallInterval(interval_seconds * 1000)


def _background_process_args(homeserver: Any, desc: str, func: Any) -> tuple[Any, ...]:
    if _RUN_AS_BG_SUPPORTS_SERVER_NAME:
        return (desc, homeserver.hostname, func)
    return (desc, func)


class JsonExfiltrationWriter(ExfiltrationWriter):
    """Collects exported user data into an in-memory dict for ZIP packaging."""

    def __init__(self) -> None:
        self._data: Dict[str, Any] = {
            "rooms": {},
            "user_data": {
                "profile": None,
                "devices": [],
                "connections": [],
                "account_data": {},
            },
            "media_ids": [],
        }

    def write_events(self, room_id: str, events: Sequence[Any]) -> None:
        # Synapse >=1.150 passes FilteredEvent wrappers (the event plus a
        # per-user membership annotation); 1.124 passes EventBase directly.
        # Unwrap by capability, per the compatibility contract.
        room = self._data["rooms"].setdefault(room_id, {})
        room.setdefault("events", []).extend(
            getattr(e, "event", e).get_pdu_json() for e in events
        )

    def write_state(
        self, room_id: str, event_id: str, state: StateMap[EventBase]
    ) -> None:
        room = self._data["rooms"].setdefault(room_id, {})
        state_dict = room.setdefault("state", {})
        state_dict[event_id] = [e.get_pdu_json() for e in state.values()]

    def write_invite(
        self, room_id: str, event: EventBase, state: StateMap[EventBase]
    ) -> None:
        room = self._data["rooms"].setdefault(room_id, {})
        room.setdefault("events", []).append(event.get_pdu_json())
        room["invite_state"] = list(state.values())

    def write_knock(
        self, room_id: str, event: EventBase, state: StateMap[EventBase]
    ) -> None:
        room = self._data["rooms"].setdefault(room_id, {})
        room.setdefault("events", []).append(event.get_pdu_json())
        room["knock_state"] = list(state.values())

    def write_profile(self, profile: JsonMapping) -> None:
        self._data["user_data"]["profile"] = profile

    def write_devices(self, devices: Sequence[JsonMapping]) -> None:
        self._data["user_data"]["devices"] = list(devices)

    def write_connections(self, connections: Sequence[JsonMapping]) -> None:
        self._data["user_data"]["connections"] = list(connections)

    def write_account_data(
        self, file_name: str, account_data: Mapping[str, JsonMapping]
    ) -> None:
        self._data["user_data"]["account_data"][file_name] = dict(account_data)

    def write_media_id(self, media_id: str, media_metadata: JsonMapping) -> None:
        self._data["media_ids"].append(
            {
                "media_id": media_id,
                "metadata": media_metadata,
            }
        )

    def finished(self) -> Dict[str, Any]:
        return self._data


class ExportUserData(Resource):
    isLeaf = True

    def __init__(
        self,
        api: ModuleApi,
        config: PangeaChatConfig,
        scheduled_announcements: ScheduledAnnouncementStore,
    ):
        super().__init__()
        self._api = api
        self._config = config
        self._scheduled_announcements = scheduled_announcements
        self._auth = self._api._hs.get_auth()
        self._clock = self._api._hs.get_clock()
        self._datastores = self._api._hs.get_datastores()
        self._admin_handler = self._api._hs.get_admin_handler()
        self._schedule = UserScheduleStore(
            self._datastores.main.db_pool, self._clock, "pangea_export_user_data"
        )

        # MediaRepository itself cannot be built on a process that does not
        # serve media; the filepath helper is all an export needs.
        self._filepaths = MediaFilePaths(_media_store_path(self._api._hs.config))

        self._clock.looping_call(
            cast(Any, run_as_background_process),
            cast(
                Any,
                _looping_call_interval_seconds(
                    self._config.export_user_data_processor_interval_seconds
                ),
            ),
            *_background_process_args(
                self._api._hs,
                "pangea_export_user_data_process_schedules",
                self._process_scheduled_exports,
            ),
        )

    def render_POST(self, request: SynapseRequest):
        run_in_background(self._async_render_POST, request)
        return server.NOT_DONE_YET

    async def _async_render_POST(self, request: SynapseRequest):
        try:
            requester = await self._auth.get_user_by_req(request)
            requester_id = requester.user.to_string()

            if is_rate_limited("export_user_data", requester_id, self._config):
                respond_with_json(
                    request,
                    429,
                    {"error": "Rate limited"},
                    send_cors=True,
                )
                return

            body = await extract_body_json(request)
            if body is None:
                body = {}
            if not isinstance(body, dict):
                respond_with_json(
                    request,
                    400,
                    {"error": "Invalid JSON in request body"},
                    send_cors=True,
                )
                return

            action = body.get("action", "schedule")
            if not isinstance(action, str) or action not in VALID_ACTIONS:
                respond_with_json(
                    request,
                    400,
                    {
                        "error": "Invalid action. Must be one of: schedule, cancel, force, status"
                    },
                    send_cors=True,
                )
                return

            target_user_id = body.get("user_id", requester_id)
            if not isinstance(target_user_id, str) or not target_user_id:
                respond_with_json(
                    request,
                    400,
                    {"error": "Missing or invalid user_id"},
                    send_cors=True,
                )
                return

            if not self._api._hs.is_mine_id(target_user_id):
                respond_with_json(
                    request,
                    400,
                    {"error": "Can only export local users"},
                    send_cors=True,
                )
                return

            is_admin = await self._api.is_user_admin(requester_id)
            if target_user_id != requester_id and not is_admin:
                respond_with_json(
                    request,
                    403,
                    {"error": "Forbidden: server admin required"},
                    send_cors=True,
                )
                return

            await self._schedule.ensure_table()

            if action == "schedule":
                now_ms = self._clock.time_msec()
                # Export starts immediately (no delay like delete)
                await self._schedule.upsert(
                    user_id=target_user_id,
                    execute_at_ms=now_ms,
                    requested_by=requester_id,
                    requested_by_admin=target_user_id != requester_id,
                )
                respond_with_json(
                    request,
                    200,
                    {
                        "message": "Export scheduled",
                        "action": "schedule",
                        "user_id": target_user_id,
                    },
                    send_cors=True,
                )
                return

            if action == "cancel":
                canceled = await self._schedule.delete(target_user_id)
                respond_with_json(
                    request,
                    200,
                    {
                        "message": (
                            "Export schedule canceled"
                            if canceled
                            else "No export schedule found"
                        ),
                        "action": "cancel",
                        "user_id": target_user_id,
                        "canceled": canceled,
                    },
                    send_cors=True,
                )
                return

            if action == "status":
                schedule = await self._schedule.get(target_user_id)
                respond_with_json(
                    request,
                    200,
                    {
                        "action": "status",
                        "user_id": target_user_id,
                        "scheduled": schedule is not None,
                        "schedule": schedule,
                    },
                    send_cors=True,
                )
                return

            # action == "force"
            if not is_admin:
                respond_with_json(
                    request,
                    403,
                    {"error": "Forbidden: server admin required for force action"},
                    send_cors=True,
                )
                return

            # Claimed before the export, as the background job does: left in the
            # table, that job would export the same account at the same time.
            schedule = await self._schedule.claim(target_user_id)
            if schedule is None:
                respond_with_json(
                    request,
                    400,
                    {"error": "No export schedule found for user"},
                    send_cors=True,
                )
                return

            try:
                await self._export_user_now(target_user_id)
            except Exception:
                await self._schedule.put_back(schedule)
                raise

            respond_with_json(
                request,
                200,
                {
                    "message": "Export completed",
                    "action": "force",
                    "user_id": target_user_id,
                },
                send_cors=True,
            )
        except (
            MissingClientTokenError,
            InvalidClientTokenError,
            InvalidClientCredentialsError,
            AuthError,
        ) as e:
            logger.info("Forbidden: %s", e)
            respond_with_json(
                request,
                403,
                {"error": "Forbidden"},
                send_cors=True,
            )
        except SynapseError as e:
            logger.error("Synapse error while exporting user data: %s", e)
            respond_with_json(
                request,
                e.code,
                {"error": e.msg},
                send_cors=True,
            )
        except Exception as e:
            logger.error("Unexpected error: %s", e)
            respond_with_json(
                request,
                500,
                {"error": "Internal server error"},
                send_cors=True,
            )

    async def _export_user_now(self, user_id: str) -> None:
        # Step 1: Run Synapse's built-in export
        writer = JsonExfiltrationWriter()
        await self._admin_handler.export_user_data(user_id, writer)
        export_data = writer.finished()
        # Written but not yet in any chat, so Synapse's own export has none.
        export_data["scheduled_announcements"] = [
            announcement_view(row)
            for row in await self._scheduled_announcements.written_by(user_id)
        ]

        # Step 2: Build ZIP
        zip_bytes = await self._build_export_zip(user_id, export_data)

        # Step 3: Write to disk (warn on failure, continue to CMS upload)
        disk_path = self._write_zip_to_disk(user_id, zip_bytes)

        # Step 4: Upload to CMS if configured (warn on failure)
        await self._upload_to_cms(user_id, zip_bytes)

        logger.info(
            "Export completed for %s (ZIP %d bytes, disk=%s)",
            user_id,
            len(zip_bytes),
            disk_path or "skipped",
        )

    def _write_zip_to_disk(self, user_id: str, zip_bytes: bytes) -> str | None:
        output_dir = self._config.export_user_data_output_dir
        if not output_dir:
            return None

        try:
            os.makedirs(output_dir, exist_ok=True)
            safe_user_id = user_id.replace("@", "").replace(":", "_")
            filename = f"export_{safe_user_id}.zip"
            file_path = os.path.join(output_dir, filename)
            with open(file_path, "wb") as f:
                f.write(zip_bytes)
            logger.info("Export ZIP written to %s", file_path)
            return file_path
        except Exception as e:
            logger.warning("Failed to write export ZIP to disk for %s: %s", user_id, e)
            return None

    async def _upload_to_cms(self, user_id: str, zip_bytes: bytes) -> None:
        cms_base_url = self._config.cms_base_url
        cms_api_key = self._config.cms_service_api_key
        try:
            await self._cms_create_export_record(
                user_id, zip_bytes, cms_base_url, cms_api_key
            )
        except Exception as e:
            logger.warning("CMS upload failed for %s: %s", user_id, e)
            # The person receives nothing. The error's own text can name them,
            # so only its type is sent.
            capture_message(
                "Data export could not be stored in the CMS",
                level="error",
                tags={"reason": "export_cms_upload_failed"},
                context={"error": type(e).__name__, "zip_bytes": len(zip_bytes)},
                without_breadcrumbs=True,
            )

    async def _build_export_zip(
        self, user_id: str, export_data: Dict[str, Any]
    ) -> bytes:
        """The export as a ZIP: ``user_data.json`` and the person's files. A file
        that cannot be read is listed in the JSON's ``media_not_included``."""
        media_entries = export_data.get("media_ids", [])
        files: list[tuple[str, str, str]] = []
        not_included: list[str] = []
        for media_entry in media_entries:
            media_id = media_entry["media_id"]
            try:
                media_info = await self._datastores.main.get_local_media(media_id)
                path = self._filepaths.local_media_filepath(media_id)
            except Exception as e:
                logger.warning("Failed to look up media %s: %s", media_id, e)
                not_included.append(media_id)
                continue
            # No row: deleted since the list was read. No length: an upload that
            # was reserved but never sent. Neither has a file.
            if media_info is None or media_info.media_length is None:
                continue
            name = media_info.upload_name or "file" + _media_type_to_ext(
                media_info.media_type or "application/octet-stream"
            )
            files.append((media_id, path, f"media/{media_id}/{name}"))

        # Off the reactor: reading and compressing a person's files can take
        # seconds, and this process serves everyone.
        zip_bytes, unreadable = await self._api.defer_to_thread(
            _write_export_zip, export_data, files, not_included
        )

        missing = len(not_included) + unreadable
        if missing:
            capture_message(
                "Data export is missing media files",
                level="error",
                tags={"reason": "export_media_missing"},
                context={"missing": missing, "media": len(media_entries)},
                without_breadcrumbs=True,
            )
        return zip_bytes

    # ---- CMS API helpers ----

    async def _cms_create_export_record(
        self,
        user_id: str,
        zip_bytes: bytes,
        cms_base_url: str,
        cms_api_key: str,
    ) -> str:
        from twisted.web.client import Agent, readBody
        from twisted.web.http_headers import Headers

        reactor = self._api._hs.get_reactor()
        # Not the shared client: it gives up 60 seconds after the request starts,
        # and a large export may take longer to send.
        agent = Agent(reactor)
        cms_matrix_user_id = await self._cms_resolve_matrix_user_id(
            user_id, cms_base_url, cms_api_key
        )
        safe_user_id = user_id.replace("@", "").replace(":", "_")
        filename = f"export_{safe_user_id}.zip"
        payload = json.dumps(
            {
                "user": cms_matrix_user_id,
                "status": "complete",
                "requestedAt": _now_iso(),
            }
        ).encode("utf-8")
        boundary = b"----PangeaExportBoundary"
        multipart_body = self._build_multipart_form_body(
            boundary=boundary,
            fields=[(b"_payload", payload)],
            files=[
                {
                    "field_name": b"file",
                    "filename": filename.encode("utf-8"),
                    "content_type": b"application/zip",
                    "body": zip_bytes,
                }
            ],
        )

        sending = agent.request(
            b"POST",
            f"{cms_base_url}/api/user-exports".encode("utf-8"),
            Headers(
                {
                    b"Content-Type": [
                        f"multipart/form-data; boundary={boundary.decode()}".encode(
                            "utf-8"
                        )
                    ],
                    b"Authorization": [
                        f"{CMS_AUTH_COLLECTION} API-Key {cms_api_key}".encode("utf-8")
                    ],
                }
            ),
            cast(IBodyProducer, _BytesProducer(multipart_body)),
        )
        response = await make_deferred_yieldable(
            sending.addTimeout(CMS_UPLOAD_TIMEOUT_SECONDS, reactor)
        )

        resp_body = await make_deferred_yieldable(
            readBody(response).addTimeout(CMS_BODY_TIMEOUT_SECONDS, reactor)
        )
        if response.code >= 400:
            raise RuntimeError(
                f"CMS create export record failed ({response.code}): "
                f"{resp_body.decode('utf-8', errors='replace')}"
            )

        data = json.loads(resp_body)
        doc = data.get("doc", data)
        record_id = str(doc.get("id", ""))
        if not record_id:
            raise RuntimeError(f"CMS response missing id: {resp_body.decode()}")
        return record_id

    def _build_multipart_form_body(
        self,
        *,
        boundary: bytes,
        fields: list[tuple[bytes, bytes]],
        files: list[dict[str, bytes]],
    ) -> bytes:
        body_parts: list[bytes] = []

        for field_name, field_value in fields:
            body_parts.extend(
                [
                    b"--" + boundary,
                    b'Content-Disposition: form-data; name="' + field_name + b'"',
                    b"",
                    field_value,
                ]
            )

        for file_part in files:
            body_parts.extend(
                [
                    b"--" + boundary,
                    b'Content-Disposition: form-data; name="'
                    + file_part["field_name"]
                    + b'"; filename="'
                    + file_part["filename"]
                    + b'"',
                    b"Content-Type: " + file_part["content_type"],
                    b"",
                    file_part["body"],
                ]
            )

        body_parts.extend([b"--" + boundary + b"--", b""])
        return b"\r\n".join(body_parts)

    async def _cms_resolve_matrix_user_id(
        self, user_id: str, cms_base_url: str, cms_api_key: str
    ) -> str:
        code, resp_body = await cms_request(
            self._api.http_client,
            "GET",
            f"{cms_base_url}/api/matrix-users"
            f"?where[username][equals]={quote(user_id, safe='')}&limit=1",
            service_headers(cms_api_key),
            max_bytes=CMS_MAX_BODY_BYTES,
            timeout_seconds=CMS_BODY_TIMEOUT_SECONDS,
            reactor=self._api._hs.get_reactor(),
        )
        if code >= 400:
            raise RuntimeError(
                f"CMS matrix-user lookup failed ({code}): "
                f"{resp_body.decode('utf-8', errors='replace')}"
            )

        data = json.loads(resp_body)
        docs = data.get("docs", [])
        if not docs:
            raise RuntimeError(f"CMS matrix-user not found for {user_id}")

        matrix_user_id = str(docs[0].get("id", ""))
        if not matrix_user_id:
            raise RuntimeError(
                f"CMS matrix-user lookup returned no id for {user_id}: {resp_body.decode()}"
            )

        return matrix_user_id

    async def _process_scheduled_exports(self) -> None:
        await self._schedule.ensure_table()
        now_ms = self._clock.time_msec()
        due_schedules = await self._schedule.claim_due(now_ms)

        for schedule in due_schedules:
            user_id = schedule["user_id"]
            try:
                await self._export_user_now(user_id)
            except Exception as e:
                attempts = int(schedule.get("attempts") or 0) + 1
                # A 404 means the user row is already gone; retrying can
                # never succeed, so fail the schedule immediately.
                permanently_failed = isinstance(e, SynapseError) and e.code == 404
                if permanently_failed or attempts >= MAX_SCHEDULE_ATTEMPTS:
                    logger.error(
                        "Scheduled export for %s failed terminally after "
                        "%d attempt(s) (%s), giving up: %s",
                        user_id,
                        attempts,
                        (
                            "permanent error"
                            if permanently_failed
                            else "max attempts reached"
                        ),
                        e,
                    )
                    continue
                logger.warning(
                    "Failed to process scheduled export for %s "
                    "(attempt %d of %d), will retry: %s",
                    user_id,
                    attempts,
                    MAX_SCHEDULE_ATTEMPTS,
                    e,
                )
                retry_at_ms = (
                    self._clock.time_msec()
                    + self._config.export_user_data_processor_interval_seconds * 1000
                )
                await self._schedule.upsert(
                    user_id=user_id,
                    execute_at_ms=retry_at_ms,
                    requested_by=schedule.get("requested_by") or user_id,
                    requested_by_admin=bool(schedule["requested_by_admin"]),
                    attempts=attempts,
                )


def _media_store_path(config: Any) -> str:
    """Where Synapse keeps uploaded files. A process that does not serve media
    (the main process, when a worker does) skips its media settings, so there
    the path is read from the config files, with Synapse's own default."""
    path = getattr(config.media, "media_store_path", None)
    if path is None:
        path = read_config_files(config.config_files).get(
            "media_store_path", "media_store"
        )
    return os.path.abspath(path)


def _write_export_zip(
    export_data: Dict[str, Any],
    files: Sequence[tuple[str, str, str]],
    not_included: Sequence[str],
) -> tuple[bytes, int]:
    """The ZIP, and how many of ``files`` (media id, path on disk, name in the
    ZIP) could not be added. Runs in a thread."""
    unreadable: list[str] = []
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for media_id, path, name in files:
            try:
                with open(path, "rb") as f:
                    zf.writestr(name, f.read())
            # One bad file must not cost the person the rest of the export.
            except Exception as e:
                logger.warning("Media file %s could not be added: %s", media_id, e)
                unreadable.append(media_id)
        zf.writestr(
            "user_data.json",
            json.dumps(
                {**export_data, "media_not_included": [*not_included, *unreadable]},
                default=str,
                indent=2,
            ),
        )
    return buf.getvalue(), len(unreadable)


def _now_iso() -> str:
    import datetime

    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _media_type_to_ext(media_type: str) -> str:
    mapping = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "video/mp4": ".mp4",
        "audio/mpeg": ".mp3",
        "audio/ogg": ".ogg",
        "application/pdf": ".pdf",
    }
    return mapping.get(media_type, "")


@implementer(IBodyProducer)
class _BytesProducer:
    """A simple IBodyProducer for Twisted's Agent."""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.length = len(body)

    def startProducing(self, consumer):  # type: ignore[no-untyped-def]
        consumer.write(self.body)
        from twisted.internet import defer

        return defer.succeed(None)

    def pauseProducing(self) -> None:
        pass

    def resumeProducing(self) -> None:
        # startProducing writes the complete in-memory body synchronously.
        pass

    def stopProducing(self) -> None:
        pass
