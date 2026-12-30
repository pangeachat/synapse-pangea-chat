"""Scheduled announcements on a real Synapse and Postgres: posted by the real
once-a-minute look, a server killed mid-send, a deleted account and the data
export. It waits for real looks, so this class is in
``scripts/select_tests.py``'s measured list."""

from __future__ import annotations

import asyncio
import io
import json
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import psycopg2
import requests

from synapse_pangea_chat.scheduled_announcements.sender import (
    STUCK_MS,
    TICK_SECONDS,
)

from .base_e2e import SERVER_NAME, BaseSynapseE2ETest

ROUTE = "/_synapse/client/pangea/v1/scheduled_announcements"
# As the app makes the chat: members read, admins post.
CHAT_POWER = {"events_default": 50, "state_default": 50, "users_default": 0}
TEXT = {
    "msgtype": "m.text",
    "body": "No class on Friday",
    "format": "org.matrix.custom.html",
    "formatted_body": "<p>No class on <strong>Friday</strong></p>",
}


class TestScheduledAnnouncementsE2E(BaseSynapseE2ETest):
    def ask(self, method: str, path: str, token: str, body: Any = None, **kw: Any):
        return requests.request(
            method,
            self.server_url + path,
            json=body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=kw.pop("timeout", 60),
            **kw,
        )

    def call(self, method: str, path: str, token: str, body: Any = None) -> Any:
        resp = self.ask(method, path, token, body)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def course(self) -> None:
        """A course with two admins and a student, and its Announcements chat."""
        await self.homeserver()
        self.teacher_id, self.teacher = await self.new_user("teacher")
        self.co_id, self.co_teacher = await self.new_user("coteacher")
        _, self.student = await self.new_user("student")
        admins = {"users": {self.teacher_id: 100, self.co_id: 100}}
        self.room = self.create(
            {
                "creation_content": {"type": "m.space"},
                "power_level_content_override": admins,
            }
        )
        self.chat = self.create(
            {
                "room_alias_name": f"announcementsChat_{self.tag}",
                "power_level_content_override": {**CHAT_POWER, **admins},
            }
        )
        self.call(
            "PUT",
            f"/_matrix/client/v3/rooms/{quote(self.room)}/state/m.space.child/"
            f"{quote(self.chat)}",
            self.teacher,
            {"via": [SERVER_NAME]},
        )

    def create(self, extra: Dict[str, Any]) -> str:
        room = self.call(
            "POST",
            "/_matrix/client/v3/createRoom",
            self.teacher,
            {"preset": "public_chat", **extra},
        )["room_id"]
        for token in (self.co_teacher, self.student):
            self.call("POST", f"/_matrix/client/v3/join/{quote(room)}", token, {})
        return room

    def add(self, *messages: Dict[str, Any], in_ms: int, token: str = "") -> Any:
        return self.call(
            "POST",
            ROUTE,
            token or self.teacher,
            {
                "room_id": self.room,
                "chat_room_id": self.chat,
                "messages": list(messages),
                "send_at_ms": int(time.time() * 1000) + in_ms,
            },
        )

    def on(self, row: Dict[str, Any]) -> Dict[str, Any]:
        return {"room_id": self.room, "id": row["id"], "version": row["version"]}

    def rows(self) -> List[Dict[str, Any]]:
        path = f"{ROUTE}?room_id={quote(self.room)}"
        return self.call("GET", path, self.co_teacher)["announcements"]

    def posted(self) -> List[Dict[str, Any]]:
        """The chat's messages as a student reads them, oldest first."""
        page = self.call(
            "GET",
            f"/_matrix/client/v3/rooms/{quote(self.chat)}/messages?dir=b&limit=50",
            self.student,
        )
        return [e for e in reversed(page["chunk"]) if e["type"] == "m.room.message"]

    async def until(self, check: Any, what: str, seconds: float) -> Any:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            found = check()
            if found:
                return found
            await asyncio.sleep(2)  # the list allows 60 reads a minute
        self.fail(f"Timed out waiting for {what}")

    def upload(self, name: str, mimetype: str, data: bytes) -> str:
        resp = requests.post(
            f"{self.server_url}/_matrix/media/v3/upload?filename={name}",
            data=data,
            headers={
                "Authorization": f"Bearer {self.teacher}",
                "Content-Type": mimetype,
            },
            timeout=60,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["content_uri"]

    async def test_text_a_picture_and_a_file_go_out_once_at_their_time(self):
        await self.course()
        picture = {
            "msgtype": "m.image",
            "body": "map.png",
            "url": self.upload("map.png", "image/png", b"\x89PNG"),
            "info": {"mimetype": "image/png", "size": 4, "w": 1, "h": 1},
        }
        homework = {
            "msgtype": "m.file",
            "body": "homework.pdf",
            "filename": "homework.pdf",
            "url": self.upload("homework.pdf", "application/pdf", b"%PDF"),
            "info": {"mimetype": "application/pdf", "size": 4},
        }
        row = self.add(TEXT, picture, homework, in_ms=2000)
        self.assertEqual((row["state"], row["version"]), ("waiting", 1))
        self.assertEqual(row["writer"], self.teacher_id)
        self.assertEqual(self.rows(), [row])

        # The student is an ordinary member of both rooms: refused everywhere,
        # and so is a request with no sign-in.
        for method, path, body in (
            ("GET", f"{ROUTE}?room_id={quote(self.room)}", None),
            ("POST", ROUTE, {"room_id": self.room}),
            ("POST", f"{ROUTE}/change", self.on(row)),
            ("POST", f"{ROUTE}/send", self.on(row)),
            ("POST", f"{ROUTE}/delete", self.on(row)),
        ):
            self.assertEqual(
                self.ask(method, path, self.student, body).status_code, 403, path
            )
            self.assertEqual(self.ask(method, path, "no", body).status_code, 401)

        self.assertEqual(self.posted(), [], "nothing before its time")
        await self.until(lambda: not self.rows(), "the post", TICK_SECONDS + 30)
        self.assertGreaterEqual(int(time.time() * 1000), row["send_at_ms"])
        events = self.posted()
        self.assertEqual([e["content"] for e in events], [TEXT, picture, homework])
        self.assertEqual({e["sender"] for e in events}, {self.teacher_id})

    async def test_a_server_killed_between_the_claim_and_the_post_never_posts(self):
        await self.course()
        row = self.add(TEXT, in_ms=60 * 60 * 1000)
        # While this holds, Synapse can read everything but store no event, so
        # the post waits right after the claim.
        held = psycopg2.connect(self.database_url)
        try:
            held.cursor().execute("LOCK TABLE events IN EXCLUSIVE MODE")
            with self.assertRaises(requests.exceptions.ReadTimeout):
                self.ask("POST", f"{ROUTE}/send", self.teacher, self.on(row), timeout=3)
            self.assertEqual(self.state_of(row), "sending")
            attached = self._attached
            assert attached is not None
            attached.server_process.kill()
            attached.server_process.wait(timeout=10)
        finally:
            held.close()
        await self.crash_and_restart()
        self.assertEqual([r["state"] for r in self.rows()], ["sending"])
        self.assertEqual(self.posted(), [])

        # Ten minutes later. The second one shows that the look which gave the
        # first up went on to send what was due.
        self.sql(
            "UPDATE pangea_scheduled_announcement"
            " SET claimed_at_ms = claimed_at_ms - %s WHERE id = %s",
            (STUCK_MS, row["id"]),
        )
        self.add({**TEXT, "body": "second"}, in_ms=2000)
        await self.until(self.posted, "the second one", TICK_SECONDS + 30)
        (left,) = await self.until(
            lambda: self.rows() if len(self.rows()) == 1 else None, "one row", 10
        )
        self.assertEqual((left["id"], left["state"]), (row["id"], "check"))
        answer = self.ask("POST", f"{ROUTE}/send", self.teacher, self.on(left))
        self.assertEqual(
            (answer.status_code, answer.json()["errcode"]),
            (409, "ORG.PANGEA.CHANGED"),
        )
        self.assertEqual([e["content"]["body"] for e in self.posted()], ["second"])

    async def test_a_writers_rows_are_in_their_export_and_go_with_their_account(self):
        await self.course()
        _, admin = await self.new_user("serveradmin", admin=True)
        row = self.add(TEXT, in_ms=60 * 60 * 1000)
        other = self.add(
            {**TEXT, "body": "Ana's"}, in_ms=2 * 60 * 60 * 1000, token=self.co_teacher
        )

        export = "/_synapse/client/pangea/v1/export_user_data"
        for action in ("schedule", "force"):
            self.call(
                "POST", export, admin, {"action": action, "user_id": self.teacher_id}
            )
        attached = self._attached
        assert attached is not None
        name = self.teacher_id[1:].replace(":", "_")
        path = Path(attached.synapse_dir) / "export-user-data" / f"export_{name}.zip"
        with zipfile.ZipFile(io.BytesIO(path.read_bytes())) as archive:
            data = json.loads(archive.read("user_data.json"))
        self.assertEqual(data["scheduled_announcements"], [row])

        self.call(
            "POST",
            f"/_synapse/admin/v1/deactivate/{quote(self.teacher_id)}",
            admin,
            {"erase": False},
        )
        self.assertEqual(
            self.rows(),
            [
                {
                    **row,
                    "writer": None,
                    "messages": [],
                    "state": "not_sent",
                    "reason": "writer_gone",
                    "version": 2,
                },
                other,
            ],
        )

    def sql(self, statement: str, args: Any = ()) -> Optional[List[Any]]:
        conn = psycopg2.connect(self.database_url)
        try:
            with conn, conn.cursor() as cur:
                cur.execute(statement, args)
                return cur.fetchall() if cur.description else None
        finally:
            conn.close()

    def state_of(self, row: Dict[str, Any]) -> str:
        found = self.sql(
            "SELECT state FROM pangea_scheduled_announcement WHERE id = %s",
            (row["id"],),
        )
        assert found
        return found[0][0]
