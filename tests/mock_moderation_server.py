"""Mock choreo moderation server for E2E tests.

Implements POST /choreo/moderate with the ModerationResult shape, and POST
/choreo/name_check (refuses a name carrying "JUDGEME" as an insult, and
"HURTNAME" as self-harm; allows every other). /choreo/moderate flags any
text containing the marker string "FLAGME" as harassment and any text
containing "PRESERVEME" as a self-harm disclosure - the one verdict that must
never be redacted; everything else is clean. A bare
Bearer token is required, mirroring the real endpoint's has_matrix_account
gate (the mock accepts any non-empty token).
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, List, Tuple

FLAG_MARKER = "FLAGME"
#: Flagged as a self-harm disclosure, which is the one verdict whose
#: disposition is to LEAVE THE MESSAGE STANDING.
PRESERVE_MARKER = "PRESERVEME"
#: Refused by /choreo/name_check only: /choreo/moderate passes it, so a test
#: sees the third check decide.
JUDGE_MARKER = "JUDGEME"
#: Refused by /choreo/name_check with the `self_harm` reason.
SELF_HARM_NAME_MARKER = "HURTNAME"


class _RecordingHTTPServer(ThreadingHTTPServer):
    """An HTTP server that owns the list of texts the handler has seen.

    The handler reaches its server through `self.server`, which the stdlib
    types as `socketserver.BaseServer`, so bolting the attribute onto a plain
    `HTTPServer` needed a type suppression at every use. Declaring it on a
    subclass needs none.

    Threading, so `delay_seconds` holds ONE request rather than the whole
    server: a single-threaded server would serialise the concurrency the
    worker pool exists to produce, and a test of a queue that cannot be
    filled tests nothing.
    """

    daemon_threads = True

    def __init__(self, address: Tuple[str, int], handler: Any) -> None:
        super().__init__(address, handler)
        self.seen_texts: List[str] = []
        #: (name, kind) pairs /choreo/name_check was asked about, apart from
        #: `seen_texts` so chat moderation's counts are not disturbed.
        self.seen_names: List[Tuple[str, str]] = []
        # Held responses, so a test can have work genuinely in flight when it
        # stops the homeserver. Without it a drain has nothing to drain and a
        # test that claims to exercise one proves nothing.
        self.delay_seconds = 0.0
        # Answer every request with this status instead of a verdict, so a
        # test can put the service in an outage. 0 answers normally.
        self.fail_status = 0
        # Held /choreo/name_check answers only, so a test can time out the
        # names-only check while the scores still answer.
        self.name_check_delay_seconds = 0.0

    def handle_error(self, request: Any, client_address: Any) -> None:
        # A kept-alive connection the homeserver drops between tests resets
        # here; that is not a failure of anything under test.
        pass


class _MockModerationHandler(BaseHTTPRequestHandler):
    # Keep-alive, as the real service behind its load balancer: the homeserver
    # pools connections, and an HTTP/1.0 server closing each one made a second
    # call on the same save (the names-only check after the scores) fail with
    # ResponseNeverReceived on a reused, already-closed connection.
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        # Runtime-checked narrowing rather than a suppression: `self.server`
        # is typed as the base server, and this handler is only ever attached
        # to the subclass above.
        assert isinstance(self.server, _RecordingHTTPServer)
        server = self.server
        # Read the body before any early answer, so a kept-alive connection
        # never starts its next request in the middle of this one's body.
        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length) if length else b""
        if self.path not in ("/choreo/moderate", "/choreo/name_check"):
            self._send(404, {"detail": "not found"})
            return
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or not auth[len("Bearer ") :].strip():
            self._send(401, {"detail": "Could not validate Matrix token"})
            return
        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        if self.path == "/choreo/name_check":
            self._name_check(server, body)
            return
        text = body.get("text", "")
        server.seen_texts.append(text)
        if server.fail_status:
            self._send(server.fail_status, {"detail": "outage"})
            return
        if server.delay_seconds:
            time.sleep(server.delay_seconds)
        preserve = PRESERVE_MARKER in text
        # Case-blind, so a username (always lower case) can carry it.
        flagged = preserve or FLAG_MARKER in text.upper()
        if preserve:
            categories = ["self-harm/intent"]
        elif flagged:
            categories = ["harassment"]
        else:
            categories = []
        self._send(
            200,
            {
                "flagged": flagged,
                "categories": categories,
                "evaluated": True,
            },
        )

    def _name_check(self, server: "_RecordingHTTPServer", body: Any) -> None:
        name = body.get("name", "")
        server.seen_names.append((name, body.get("kind", "")))
        if server.name_check_delay_seconds:
            time.sleep(server.name_check_delay_seconds)
        if server.fail_status:
            self._send(server.fail_status, {"detail": "outage"})
            return
        upper = name.upper()
        if SELF_HARM_NAME_MARKER in upper:
            self._send(200, {"verdict": "refused", "reason": "self_harm"})
        elif JUDGE_MARKER in upper:
            self._send(200, {"verdict": "refused", "reason": "insult"})
        else:
            self._send(200, {"verdict": "allowed", "reason": None})

    def _send(self, code: int, payload: Any) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class MockModerationServer:
    def __init__(self) -> None:
        self._httpd = _RecordingHTTPServer(("127.0.0.1", 0), _MockModerationHandler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def seen_texts(self) -> List[str]:
        return self._httpd.seen_texts

    @property
    def seen_names(self) -> List[Tuple[str, str]]:
        return self._httpd.seen_names

    def hold_responses_for(self, seconds: float) -> None:
        """Make every later response take ``seconds``, so a test can stop the
        homeserver with checks genuinely in flight."""
        self._httpd.delay_seconds = seconds

    def hold_name_checks_for(self, seconds: float) -> None:
        """Make every later /choreo/name_check answer take ``seconds``."""
        self._httpd.name_check_delay_seconds = seconds

    def fail_with(self, status: int) -> None:
        """Answer every later request with ``status`` (0 to answer normally)."""
        self._httpd.fail_status = status

    def reset(self) -> None:
        """Forget the texts seen so far and answer without delay again, for a
        server that outlives one test."""
        self._httpd.seen_texts.clear()
        self._httpd.seen_names.clear()
        self._httpd.name_check_delay_seconds = 0.0
        self._httpd.delay_seconds = 0.0
        self._httpd.fail_status = 0

    @property
    def base_url(self) -> str:
        host, port = self._httpd.server_address[:2]
        # `server_address` is only `str` for AF_INET/AF_INET6; the annotation
        # admits bytes, and formatting bytes would yield a b'...' host.
        hostname = (
            host.decode("ascii") if isinstance(host, (bytes, bytearray)) else str(host)
        )
        return f"http://{hostname}:{port}"

    def start(self) -> "MockModerationServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)
