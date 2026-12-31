"""Mock of the choreographer's support handler, POST /choreo/support
(pangeachat/.github#1197): records each request and gives the answer a test
sets. Any non-empty bearer token is accepted."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List

ANSWER: Dict[str, Any] = {
    "reply": "Open Settings to change it.",
    "explained": True,
    "escalate": False,
    "escalation_reason": None,
    "team_reached": None,
}


class MockSupportServer:
    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.answer: Dict[str, Any] = dict(ANSWER)
        self.status = 200
        #: Statuses for the next requests, used up before ``status``.
        self.next_statuses: List[int] = []
        self.delay_seconds = 0.0
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                token = self.headers.get("Authorization", "")
                status, answer = mock.status, mock.answer
                if self.path != "/choreo/support":
                    status, answer = 404, {}
                elif not token.startswith("Bearer ") or not token[7:].strip():
                    status, answer = 401, {}
                else:
                    mock.requests.append(body)
                    if mock.next_statuses:
                        status = mock.next_statuses.pop(0)
                    time.sleep(mock.delay_seconds)
                raw = json.dumps(answer).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request: Any, client_address: Any) -> None:
                # A pooled connection dropped between tests is not a failure.
                pass

        self._httpd = Server(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_port}"

    def reset(self) -> None:
        self.requests.clear()
        self.answer = dict(ANSWER)
        self.status = 200
        self.next_statuses = []
        self.delay_seconds = 0.0

    def start(self) -> "MockSupportServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)
