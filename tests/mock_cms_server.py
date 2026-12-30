"""Mock CMS HTTP server for E2E tests.

Implements Payload-compatible routes for matrix-users, user-exports,
activities-v2 (looked up by activity id), media and quest-plans, backed by
in-memory storage, and the choreographer's activity read
(``/choreo/v2/activity/<id>?version=``), which a test points the module's
choreo URL at.
"""

import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

EXPECTED_AUTH_SCHEME = "service-users API-Key "


class _MockCmsHandler(BaseHTTPRequestHandler):
    """Request handler backed by the server's in-memory state."""

    # Keep-alive, as the real CMS: a server that closes each connection after
    # one answer races the module's pooled reuse of it.
    protocol_version = "HTTP/1.1"
    timeout = 1

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass  # suppress request logging in test output

    def _send_json(self, code: int, body: Any) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _read_json_body(self) -> Dict[str, Any]:
        content_length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_length) if content_length else b"{}"
        return json.loads(raw_body.decode("utf-8"))

    def _require_service_user_auth(self) -> bool:
        auth_header = self.headers.get("Authorization", "")
        if not auth_header.startswith(EXPECTED_AUTH_SCHEME):
            self._send_json(401, {"error": "Unauthorized"})
            return False
        return True

    # --- routing ---

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path.startswith("/choreo/v2/activity/"):
            self._handle_choreo_activity(parsed.path.split("/")[-1], parsed.query)
            return
        if not self._require_service_user_auth():
            return
        if parsed.path.startswith("/api/media/"):
            self._handle_get_media(parsed.path.split("/")[-1])
        elif parsed.path == "/api/matrix-users":
            self._handle_get_matrix_users(parsed.query)
        elif parsed.path == "/api/activities-v2":
            self._handle_get_activities(parsed.query)
        elif parsed.path.startswith("/api/quest-plans/"):
            self._handle_get_quest(parsed.path.split("/")[-1])
        elif parsed.path == "/api/engagement-copy":
            self._handle_get_engagement_copy(parsed.query)
        elif parsed.path == "/api/notification-log":
            self._handle_find_notification_log(parsed.query)
        elif parsed.path.startswith("/api/notification-log/"):
            self._handle_get_notification_log(unquote(parsed.path.split("/")[-1]))
        else:
            self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if not self._require_service_user_auth():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/api/user-exports":
            self._handle_create_export()
        elif parsed.path == "/api/contacts/refusal":
            self._handle_contact_refusal()
        elif parsed.path == "/api/contacts/refusal/state":
            self._handle_contact_refusal_state(clear=False)
        elif parsed.path == "/api/contacts/refusal/clear":
            self._handle_contact_refusal_state(clear=True)
        elif parsed.path == "/api/contacts/verified":
            self._handle_contact_verified()
        else:
            self._send_json(404, {"error": "Not found"})

    def do_PATCH(self) -> None:
        if not self._require_service_user_auth():
            return
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/user-exports/"):
            self._handle_update_export(parsed.path)
        elif parsed.path.startswith("/api/notification-log/"):
            self._handle_update_notification_log(unquote(parsed.path.split("/")[-1]))
        else:
            self._send_json(404, {"error": "Not found"})

    # --- notification-log: rows looked up and finished by the notice module ---

    def _handle_get_notification_log(self, record_id: str) -> None:
        state: "_MockCmsState" = self.server._state  # type: ignore[attr-defined]
        with state._lock:
            row = state.notification_log.get(record_id)
            found = json.loads(json.dumps(row)) if row is not None else None
        if found is None:
            self._send_json(404, {"errors": [{"message": "Not Found"}]})
            return
        self._send_json(200, found)

    def _handle_find_notification_log(self, query_string: str) -> None:
        wanted = parse_qs(query_string).get("where[decision_key][equals]", [None])[0]
        state: "_MockCmsState" = self.server._state  # type: ignore[attr-defined]
        with state._lock:
            docs = [
                json.loads(json.dumps(row))
                for row in state.notification_log.values()
                if row.get("decision_key") == wanted
            ]
        self._send_json(200, {"docs": docs[:1]})

    def _handle_update_notification_log(self, record_id: str) -> None:
        body = self._read_json_body()
        state: "_MockCmsState" = self.server._state  # type: ignore[attr-defined]
        # As the CMS's refuseAddressInDelivery does: no address in a delivery.
        if "@" in json.dumps((body.get("decision") or {}).get("delivery")):
            self._send_json(
                400,
                {"errors": [{"message": "A delivery record cannot hold an address."}]},
            )
            return
        with state._lock:
            row = state.notification_log.get(record_id)
            if row is None:
                found = None
            else:
                row["decision"] = {**row.get("decision", {}), **body["decision"]}
                state.notification_log_patches.append((record_id, body))
                found = json.loads(json.dumps(row))
        if found is None:
            self._send_json(404, {"errors": [{"message": "Not Found"}]})
            return
        self._send_json(200, {"doc": found})

    def _handle_get_matrix_users(self, query_string: str) -> None:
        qs = parse_qs(query_string)
        username = qs.get("where[username][equals]", [None])[0]

        state: "_MockCmsState" = self.server._state  # type: ignore[attr-defined]
        docs = state.get_matrix_users(username)
        self._send_json(200, {"docs": docs})

    # --- activities-v2 and quest-plans handlers ---

    def _handle_get_activities(self, query_string: str) -> None:
        """Answers the lookup of one activity's canonical row by its id."""
        qs = parse_qs(query_string)
        activity_id = qs.get("where[res.plan.activity_id][equals]", [None])[0]
        state: "_MockCmsState" = self.server._state  # type: ignore[attr-defined]
        status, delay_seconds = state.activity_fault(activity_id)
        if delay_seconds:
            time.sleep(delay_seconds)
        if status is not None:
            self._send_json(status, {"errors": [{"message": "CMS fault"}]})
            return
        self._send_json(200, {"docs": state.get_activities(activity_id)})

    def _handle_get_media(self, upload_id: str) -> None:
        state: "_MockCmsState" = self.server._state  # type: ignore[attr-defined]
        found = state.get_media(unquote(upload_id))
        if found is None:
            self._send_json(404, {"errors": [{"message": "Not found"}]})
            return
        doc, delay_seconds = found
        if delay_seconds:
            time.sleep(delay_seconds)
        self._send_json(200, doc)

    def _handle_choreo_activity(self, activity_id: str, query_string: str) -> None:
        """The choreographer's read of one activity at a pinned version: the
        pinned version when it is one of the activity's, else the latest with
        ``used_fallback_version``. Any Matrix token is accepted, as choreo
        checks it against the homeserver."""
        if not self.headers.get("Authorization", "").startswith("Bearer "):
            self._send_json(401, {"detail": "Unauthorized"})
            return
        state: "_MockCmsState" = self.server._state  # type: ignore[attr-defined]
        versions = state.get_activity_versions(unquote(activity_id))
        if not versions:
            self._send_json(404, {"detail": "No canonical activity"})
            return
        requested = parse_qs(query_string).get("version", [""])[0]
        known = requested in versions
        self._send_json(
            200,
            {
                "plan": {},
                "version_id": requested if known else versions[0],
                "requested_version_id": requested or None,
                "used_fallback_version": bool(requested) and not known,
            },
        )

    def _handle_get_quest(self, quest_id: str) -> None:
        state: "_MockCmsState" = self.server._state  # type: ignore[attr-defined]
        quest = state.get_quest(quest_id)
        if quest is None:
            self._send_json(404, {"errors": [{"message": "Not found"}]})
        else:
            self._send_json(200, quest)

    def _handle_get_engagement_copy(self, query_string: str) -> None:
        """A listing by key, as Payload answers ``where[key][equals]``; a seeded
        document is a published one."""
        state: "_MockCmsState" = self.server._state  # type: ignore[attr-defined]
        with state._lock:
            status = state.engagement_copy_status
            state.engagement_copy_asks.append(query_string)
            key = parse_qs(query_string).get("where[key][equals]", [""])[0]
            doc = state.engagement_copy.get(key)
        if status != 200:
            self._send_json(status, {"errors": [{"message": "unavailable"}]})
        else:
            self._send_json(200, {"docs": [doc] if doc is not None else []})

    # --- contacts/refusal (the CMS's answer to Synapse) ---

    def _handle_contact_refusal(self) -> None:
        state: _MockCmsState = self.server._state  # type: ignore[attr-defined]
        body = self._read_json_body()
        state.record_refusal_ask(self.headers.get("Authorization", ""), body)
        if state.refusal_status != 200:
            self._send_json(state.refusal_status, {"error": "unavailable"})
            return
        emails = [str(e).strip().lower() for e in body.get("emails") or []]
        category = body.get("category")
        refused = suppressed = False
        for email in emails:
            contact = state.contact_refusals.get(email)
            if contact is None:
                continue
            refused = refused or category in contact["categories"]
            suppressed = suppressed or contact["suppressed"]
        self._send_json(200, {"refused": refused, "suppressed": suppressed})

    # --- contacts/refusal/state and /clear (the app's email preferences) ---

    def _handle_contact_refusal_state(self, *, clear: bool) -> None:
        state: _MockCmsState = self.server._state  # type: ignore[attr-defined]
        body = self._read_json_body()
        state.record_refusal_ask(self.headers.get("Authorization", ""), body)
        if state.refusal_status != 200:
            self._send_json(state.refusal_status, {"error": "unavailable"})
            return
        emails = [str(e).strip().lower() for e in body.get("emails") or []]
        held = [
            state.contact_refusals[email]
            for email in emails
            if email in state.contact_refusals
        ]
        cleared = False
        if clear:
            for contact in held:
                if body.get("all_off") is True and contact["all_off"]:
                    contact["all_off"] = False
                    cleared = True
                if body.get("category") in contact["categories"]:
                    contact["categories"].discard(body["category"])
                    cleared = True
        answer: Dict[str, Any] = {
            "refused_categories": sorted(
                {category for contact in held for category in contact["categories"]}
            ),
            "all_off": any(contact["all_off"] for contact in held),
            "suppressed": any(contact["suppressed"] for contact in held),
            "disabled": any(contact["disabled"] for contact in held),
        }
        if clear:
            answer["cleared"] = cleared
        self._send_json(200, answer)

    # --- contacts/verified: is a verified educator at any of these addresses ---

    def _handle_contact_verified(self) -> None:
        state: _MockCmsState = self.server._state  # type: ignore[attr-defined]
        body = self._read_json_body()
        emails = [str(e).strip().lower() for e in body.get("emails") or []]
        state.verified_asks.append(emails)
        if state.verified_status != 200:
            self._send_json(state.verified_status, {"error": "unavailable"})
            return
        if not emails or len(emails) > 20:
            self._send_json(400, {"error": "emails_required"})
            return
        hit = any(email in state.verified_emails for email in emails)
        self._send_json(
            200, {"verified": hit, "granted_at": "2026-11-01" if hit else None}
        )

    # --- user-exports handlers ---

    def _handle_create_export(self) -> None:
        state: "_MockCmsState" = self.server._state  # type: ignore[attr-defined]
        content_type = self.headers.get("Content-Type", "")
        content_length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_length) if content_length else b""

        if not content_type.startswith("multipart/form-data"):
            self._send_json(400, {"errors": [{"message": "No files were uploaded."}]})
            return

        parsed = _parse_multipart_export_body(raw_body)
        if parsed is None:
            self._send_json(400, {"errors": [{"message": "No files were uploaded."}]})
            return

        body = parsed["payload"]
        user_id = body.get("user")
        if not isinstance(user_id, str) or not state.has_matrix_user_id(user_id):
            self._send_json(400, {"error": "Invalid matrix user relationship"})
            return

        export_doc = state.create_export(
            body,
            filename=parsed["filename"],
            mime_type="application/zip",
        )
        self._send_json(200, {"doc": export_doc})

    def _handle_update_export(self, path: str) -> None:
        state: "_MockCmsState" = self.server._state  # type: ignore[attr-defined]
        export_id = path.split("/")[-1]
        content_type = self.headers.get("Content-Type", "")
        content_length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(content_length) if content_length else b""

        if content_type.startswith("application/json"):
            doc = state.update_export_json(export_id, json.loads(raw_body or b"{}"))
        elif content_type.startswith("multipart/form-data"):
            doc = state.update_export_multipart(export_id, raw_body)
        else:
            self._send_json(400, {"error": "Unsupported Content-Type"})
            return

        if doc is None:
            self._send_json(404, {"error": "Export record not found"})
            return

        self._send_json(200, {"doc": doc})


class _MockCmsState:
    """Thread-safe in-memory store for matrix users and exports."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._matrix_users_by_username: Dict[str, Dict[str, Any]] = {}
        self._matrix_users_by_id: Dict[str, Dict[str, Any]] = {}
        self._exports_by_id: Dict[str, Dict[str, Any]] = {}
        self.contact_refusals: Dict[str, Dict[str, Any]] = {}
        self.refusal_asks: List[Tuple[str, Dict[str, Any]]] = []
        self.refusal_status = 200
        self.verified_emails: set = set()
        self.verified_asks: List[List[str]] = []
        self.verified_status = 200
        self._activities_by_id: Dict[str, List[Dict[str, Any]]] = {}
        self._activity_faults: Dict[str, Tuple[Optional[int], float]] = {}
        self._quests_by_id: Dict[str, Dict[str, Any]] = {}
        self.engagement_copy: Dict[str, Dict[str, Any]] = {}
        self.engagement_copy_asks: List[str] = []
        self.engagement_copy_status = 200
        self._activity_versions: Dict[str, List[str]] = {}
        self._media_by_id: Dict[str, Tuple[Dict[str, Any], float]] = {}
        self.notification_log: Dict[str, Dict[str, Any]] = {}
        self.notification_log_patches: List[Tuple[str, Dict[str, Any]]] = []

    def seed_activity_versions(self, activity_id: str, versions: List[str]) -> None:
        with self._lock:
            self._activity_versions[activity_id] = list(versions)

    def get_activity_versions(self, activity_id: str) -> List[str]:
        with self._lock:
            return list(self._activity_versions.get(activity_id, []))

    def seed_media(
        self, upload_id: str, doc: Dict[str, Any], delay_seconds: float
    ) -> None:
        with self._lock:
            self._media_by_id[upload_id] = (dict(doc), delay_seconds)

    def get_media(self, upload_id: str) -> Optional[Tuple[Dict[str, Any], float]]:
        with self._lock:
            return self._media_by_id.get(upload_id)

    def seed_matrix_user(self, username: str) -> Dict[str, Any]:
        with self._lock:
            existing = self._matrix_users_by_username.get(username)
            if existing is not None:
                return dict(existing)

            doc = {"id": str(uuid.uuid4()), "username": username}
            self._matrix_users_by_username[username] = doc
            self._matrix_users_by_id[doc["id"]] = doc
            return dict(doc)

    def get_matrix_users(self, username: Optional[str]) -> List[Dict[str, Any]]:
        with self._lock:
            if username is None:
                return []
            doc = self._matrix_users_by_username.get(username)
            return [dict(doc)] if doc is not None else []

    def seed_activity(self, doc: Dict[str, Any]) -> None:
        """Adds an ``activities-v2`` row; a second row for one activity id is
        kept, so a lookup can answer two."""
        activity_id = doc["res"]["plan"]["activity_id"]
        with self._lock:
            self._activities_by_id.setdefault(activity_id, []).append(dict(doc))

    def get_activities(self, activity_id: Optional[str]) -> List[Dict[str, Any]]:
        with self._lock:
            return [
                dict(doc) for doc in self._activities_by_id.get(activity_id or "", [])
            ]

    def set_activity_fault(
        self, activity_id: str, status: Optional[int], delay_seconds: float
    ) -> None:
        with self._lock:
            self._activity_faults[activity_id] = (status, delay_seconds)

    def activity_fault(self, activity_id: Optional[str]) -> Tuple[Optional[int], float]:
        with self._lock:
            return self._activity_faults.get(activity_id or "", (None, 0.0))

    def seed_quest(self, quest: Dict[str, Any]) -> None:
        with self._lock:
            self._quests_by_id[quest["id"]] = dict(quest)

    def get_quest(self, quest_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            quest = self._quests_by_id.get(quest_id)
            return dict(quest) if quest is not None else None

    def has_matrix_user_id(self, matrix_user_id: str) -> bool:
        with self._lock:
            return matrix_user_id in self._matrix_users_by_id

    def create_export(
        self,
        body: Dict[str, Any],
        *,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            export_id = str(uuid.uuid4())
            doc = {
                "id": export_id,
                "user": body["user"],
                "status": body.get("status", "pending"),
                "requestedAt": body.get("requestedAt"),
            }
            if filename is not None:
                doc["filename"] = filename
            if mime_type is not None:
                doc["mimeType"] = mime_type
            self._exports_by_id[export_id] = doc
            return dict(doc)

    def update_export_json(
        self, export_id: str, body: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            doc = self._exports_by_id.get(export_id)
            if doc is None:
                return None
            doc.update(body)
            return dict(doc)

    def update_export_multipart(
        self, export_id: str, raw_body: bytes
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            doc = self._exports_by_id.get(export_id)
            if doc is None:
                return None

            decoded_body = raw_body.decode("utf-8", errors="replace")
            if 'name="status"' in decoded_body and "complete" in decoded_body:
                doc["status"] = "complete"

            filename_marker = 'filename="'
            filename_start = decoded_body.find(filename_marker)
            if filename_start != -1:
                start = filename_start + len(filename_marker)
                end = decoded_body.find('"', start)
                doc["filename"] = decoded_body[start:end]
                doc["mimeType"] = "application/zip"

            return dict(doc)

    def record_refusal_ask(self, authorization: str, body: Dict[str, Any]) -> None:
        with self._lock:
            self.refusal_asks.append((authorization, body))

    def get_exports_for_matrix_user_id(
        self, matrix_user_id: str
    ) -> List[Dict[str, Any]]:
        with self._lock:
            return [
                dict(doc)
                for doc in self._exports_by_id.values()
                if doc.get("user") == matrix_user_id
            ]


class _CmsHttpServer(ThreadingHTTPServer):
    # A class tapping at once opens many connections together; the default
    # backlog of 5 resets the rest, which a real CMS would not.
    request_queue_size = 64


class MockCmsServer:
    """Start/stop a mock CMS HTTP server on a random port."""

    def __init__(self) -> None:
        self._state = _MockCmsState()
        self._server: Optional[_CmsHttpServer] = None
        self._thread: Optional[threading.Thread] = None

    def seed_matrix_user(self, username: str) -> Dict[str, Any]:
        return self._state.seed_matrix_user(username)

    def get_exports_for_matrix_user_id(
        self, matrix_user_id: str
    ) -> List[Dict[str, Any]]:
        return self._state.get_exports_for_matrix_user_id(matrix_user_id)

    def seed_activity(self, doc: Dict[str, Any]) -> None:
        self._state.seed_activity(doc)

    def set_contact_refusal(
        self,
        address: str,
        categories=(),
        *,
        suppressed: bool = False,
        all_off: bool = False,
        disabled: bool = False,
    ) -> None:
        """The contact holding ``address`` refuses ``categories``."""
        self._state.contact_refusals[address.lower()] = {
            "categories": set(categories),
            "suppressed": suppressed,
            "all_off": all_off,
            "disabled": disabled,
        }

    def contact_refusal(self, address: str) -> Dict[str, Any]:
        """What the contact holding ``address`` refuses now."""
        return self._state.contact_refusals[address.lower()]

    def verify_educator(self, address: str) -> None:
        """A contact at ``address`` is a verified educator."""
        self._state.verified_emails.add(address.strip().lower())

    def set_verified_status(self, status: int) -> None:
        """Answer every verified ask with ``status``: a CMS that is failing."""
        self._state.verified_status = status

    def set_refusal_status(self, status: int) -> None:
        """Answer every refusal ask with ``status``: a CMS that is failing."""
        self._state.refusal_status = status

    @property
    def refusal_asks(self) -> List[Tuple[str, Dict[str, Any]]]:
        """Each refusal ask as (Authorization header, body)."""
        return list(self._state.refusal_asks)

    def seed_quest(self, quest: Dict[str, Any]) -> None:
        self._state.seed_quest(quest)

    def seed_notification_log_row(self, row: Dict[str, Any]) -> None:
        """A Notification_Log row, by its ``id``, with its ``decision_key``."""
        with self._state._lock:
            self._state.notification_log[row["id"]] = json.loads(json.dumps(row))

    def notification_log_row(self, record_id: str) -> Optional[Dict[str, Any]]:
        with self._state._lock:
            row = self._state.notification_log.get(record_id)
            return json.loads(json.dumps(row)) if row is not None else None

    def notification_log_patches(self) -> List[Tuple[str, Dict[str, Any]]]:
        with self._state._lock:
            return list(self._state.notification_log_patches)

    def seed_engagement_copy(self, key: str, email: Optional[Dict[str, Any]]) -> None:
        """Publish a notice's email copy, or with None unpublish it."""
        with self._state._lock:
            if email is None:
                self._state.engagement_copy.pop(key, None)
            else:
                self._state.engagement_copy[key] = {
                    "key": key,
                    "_status": "published",
                    "copies": [{"copy_key": key.split("/")[-1], "email": email}],
                }

    def set_engagement_copy_status(self, status: int) -> None:
        with self._state._lock:
            self._state.engagement_copy_status = status

    def engagement_copy_asks(self) -> List[str]:
        with self._state._lock:
            return list(self._state.engagement_copy_asks)

    def seed_activity_versions(self, activity_id: str, versions: List[str]) -> None:
        """The versions choreo knows for an activity, latest first."""
        self._state.seed_activity_versions(activity_id, versions)

    def seed_media(
        self, upload_id: str, doc: Dict[str, Any], *, delay_seconds: float = 0.0
    ) -> None:
        """A ``media`` row, answered after ``delay_seconds``."""
        self._state.seed_media(upload_id, doc, delay_seconds)

    def set_activity_fault(
        self,
        activity_id: str,
        *,
        status: Optional[int] = None,
        delay_seconds: float = 0.0,
    ) -> None:
        """Answer ``status`` for this activity's lookup, after waiting
        ``delay_seconds``: a CMS that is down or slow."""
        self._state.set_activity_fault(activity_id, status, delay_seconds)

    def start(self) -> str:
        """Start the server and return its base URL (e.g. http://127.0.0.1:PORT)."""
        # Threaded, so a request held open (a slow CMS) never stalls the rest.
        self._server = _CmsHttpServer(("127.0.0.1", 0), _MockCmsHandler)
        self._server._state = self._state  # type: ignore[attr-defined]
        port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{port}"

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        if self._thread:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None


def _parse_multipart_export_body(raw_body: bytes) -> Optional[Dict[str, Any]]:
    line_end = raw_body.find(b"\r\n")
    if line_end == -1:
        return None

    boundary = raw_body[:line_end]
    if not boundary.startswith(b"--"):
        return None

    payload: Optional[Dict[str, Any]] = None
    filename: Optional[str] = None

    for part in raw_body.split(boundary):
        stripped_part = part.strip()
        if not stripped_part or stripped_part == b"--":
            continue

        if stripped_part.startswith(b"--"):
            stripped_part = stripped_part[2:].lstrip(b"\r\n")
            if not stripped_part:
                continue

        headers, separator, body = stripped_part.partition(b"\r\n\r\n")
        if not separator:
            continue

        content_disposition: Optional[str] = None
        for header_line in headers.split(b"\r\n"):
            try:
                decoded_header = header_line.decode("utf-8")
            except UnicodeDecodeError:
                decoded_header = header_line.decode("utf-8", errors="replace")

            if decoded_header.lower().startswith("content-disposition:"):
                content_disposition = decoded_header
                break

        if content_disposition is None:
            continue

        body = body.removesuffix(b"\r\n")

        if 'name="_payload"' in content_disposition:
            payload = json.loads(body.decode("utf-8"))

        if 'filename="' in content_disposition:
            filename_start = content_disposition.find('filename="') + len('filename="')
            filename_end = content_disposition.find('"', filename_start)
            if filename_end != -1:
                filename = content_disposition[filename_start:filename_end]

    if payload is None or filename is None:
        return None

    return {"payload": payload, "filename": filename}
