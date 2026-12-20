"""Notice destinations: what a request may ask a link to open, the second
signed link, where each kind lands when clicked, and what the open records
(notice-delivery.instructions.md, "Email and links"; docs/notice-delivery-api.md,
"Destinations").
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from synapse_pangea_chat import PangeaChat
from synapse_pangea_chat.notice_delivery import tokens
from synapse_pangea_chat.notice_delivery.click import NoticeClick
from synapse_pangea_chat.notice_delivery.common import dashboard_url
from synapse_pangea_chat.notice_delivery.deliver import DeliverNotice
from synapse_pangea_chat.notice_delivery.request import Destination, NoticeRequest
from synapse_pangea_chat.notice_delivery.schedule import NoticeSchedule
from tests.test_notice_content import request_body
from tests.test_notice_delivery_unit import (
    NOW_MS,
    SECRET,
    USER,
    _api,
    _config,
    _direct_push,
    _FakeRequest,
)
from tests.test_notice_schedule import SQLPool

from . import notice_cms_stub


def setUpModule() -> None:
    notice_cms_stub.start()


def tearDownModule() -> None:
    notice_cms_stub.stop()


HOSTS = ["calendar.app.google", "admin.pangea.chat"]
BOOKING = "https://calendar.app.google/abc123"
COURSE = {"kind": "course", "course_room_id": "!course:x"}


def body_with(destination=None, secondary=None, method="email-only"):
    body = request_body(method)
    del body["activity_id"]
    if destination is not None:
        body["destination"] = destination
    if secondary is not None:
        body["secondary_destination"] = secondary
        body["email"]["html"] += '<a href="{{cta2_url}}">Book</a>'
        body["email"]["text"] += "\nBook {{cta2_url}}"
    return body


def parse(body):
    return NoticeRequest.parse(body, external_link_hosts=HOSTS)


def session(n):
    return {
        "kind": "activity",
        "activity_id": f"activity-{n}",
        "session_room_id": f"!s{n}:x",
    }


def body_with_items(n, destination=COURSE):
    """A request listing ``n`` sessions, each with its own item slot in both bodies."""
    body = body_with(destination)
    body["item_destinations"] = [session(i) for i in range(1, n + 1)]
    for i in range(1, n + 1):
        body["email"]["html"] += f'<a href="{{{{item{i}_url}}}}">Join {i}</a>'
        body["email"]["text"] += f"\nJoin{i} {{{{item{i}_url}}}}"
    return body


class TestDestinationParsing(unittest.TestCase):
    def test_top_level_ids_without_a_destination_mean_an_activity_or_the_app(self):
        req = NoticeRequest.parse(request_body())
        self.assertEqual(
            req.destination, Destination("activity", activity_id="activity-1")
        )
        self.assertIsNone(req.secondary_destination)
        with_session = {**request_body(), "session_room_id": "!s:x"}
        self.assertEqual(
            NoticeRequest.parse(with_session).destination.compact(),
            {"k": "activity", "a": "activity-1", "s": "!s:x"},
        )
        self.assertEqual(parse(body_with()).destination, Destination("app"))

    def test_each_kind_and_its_compact_form(self):
        cases = {
            "app": ({"kind": "app"}, {"k": "app"}),
            "activity": (
                {"kind": "activity", "activity_id": "act-2", "session_room_id": "!s:x"},
                {"k": "activity", "a": "act-2", "s": "!s:x"},
            ),
            "course": (COURSE, {"k": "course", "c": "!course:x"}),
            "subscription": ({"kind": "subscription"}, {"k": "subscription"}),
            "external": (
                {"kind": "external", "url": BOOKING},
                {"k": "external", "u": BOOKING},
            ),
            "workspace": (
                {"kind": "workspace", "path": "/?c=%21course%3Ax&left=practice"},
                {"k": "workspace", "p": "/?c=%21course%3Ax&left=practice"},
            ),
        }
        for kind, (given, compact) in cases.items():
            with self.subTest(kind=kind):
                req = parse(body_with(given))
                self.assertEqual(req.destination.kind, kind)
                self.assertEqual(req.destination.compact(), compact)

    def test_a_destination_object_wins_over_top_level_ids(self):
        body = {**body_with(COURSE), "activity_id": "activity-1"}
        self.assertEqual(parse(body).destination.kind, "course")

    def test_rejects_malformed_destinations_with_a_reason(self):
        cases = {
            "not an object": "a string",
            "unknown kind": {"kind": "map"},
            "activity without id": {"kind": "activity"},
            "course without room": {"kind": "course"},
            "course with a bad room id": {"kind": "course", "course_room_id": "course"},
            "external without url": {"kind": "external"},
            "external over http": {
                "kind": "external",
                "url": "http://calendar.app.google/x",
            },
            "workspace without path": {"kind": "workspace"},
            "workspace with a host": {"kind": "workspace", "path": "//evil.example/x"},
            "workspace with a scheme": {
                "kind": "workspace",
                "path": "/https://evil.example",
            },
            "workspace not rooted": {"kind": "workspace", "path": "?c=x"},
            "external to an unlisted host": {
                "kind": "external",
                "url": "https://evil.example/x",
            },
            "external to a host prefix": {
                "kind": "external",
                "url": "https://calendar.app.google.evil.example/x",
            },
            "app with an id": {"kind": "app", "activity_id": "act"},
            "subscription with a url": {"kind": "subscription", "url": BOOKING},
            "course with an activity": {**COURSE, "activity_id": "act"},
            "dashboard with a bad room id": {
                "kind": "dashboard",
                "course_room_id": "x",
            },
            "dashboard with a url": {"kind": "dashboard", "url": BOOKING},
        }
        for name, destination in cases.items():
            with self.subTest(name=name), self.assertRaises(ValueError) as error:
                parse(body_with(destination))
            self.assertTrue(str(error.exception), name)
            with (
                self.subTest(name=name, slot="secondary"),
                self.assertRaises(ValueError),
            ):
                parse(body_with(secondary=destination))

    def test_the_allowlist_is_the_configured_one(self):
        body = body_with({"kind": "external", "url": "https://other.example/x"})
        with self.assertRaises(ValueError):
            parse(body)
        req = NoticeRequest.parse(body, external_link_hosts=["other.example"])
        self.assertEqual(req.destination.url, "https://other.example/x")
        # The module default applies when the caller passes nothing.
        NoticeRequest.parse(body_with({"kind": "external", "url": BOOKING}))

    def test_a_second_link_needs_its_slot_in_both_bodies_and_only_then(self):
        req = parse(body_with(COURSE, {"kind": "external", "url": BOOKING}))
        self.assertEqual(req.secondary_destination.kind, "external")
        for field in ("html", "text"):
            body = body_with(COURSE, {"kind": "external", "url": BOOKING})
            body["email"][field] = body["email"][field].replace("{{cta2_url}}", "")
            with (
                self.subTest(missing=field),
                self.assertRaisesRegex(ValueError, "cta2_url"),
            ):
                parse(body)
        body = body_with(COURSE)
        body["email"]["html"] += "{{cta2_url}}"
        with self.assertRaisesRegex(ValueError, "no secondary_destination"):
            parse(body)

    def test_a_list_of_up_to_five_links_each_needs_its_slot_and_no_slot_is_left_unfilled(
        self,
    ):
        req = parse(body_with_items(5))
        self.assertEqual(
            [d.compact()["a"] for d in req.item_destinations],
            [f"activity-{i}" for i in range(1, 6)],
        )
        self.assertEqual(parse(body_with(COURSE)).item_destinations, ())
        for field in ("html", "text"):
            body = body_with_items(3)
            body["email"][field] = body["email"][field].replace("{{item2_url}}", "")
            with (
                self.subTest(missing=field),
                self.assertRaisesRegex(ValueError, "item2_url"),
            ):
                parse(body)
        body = body_with_items(2)
        body["email"]["html"] += "{{item3_url}}"
        with self.assertRaisesRegex(ValueError, "item3_url.*2 item_destinations"):
            parse(body)
        for bad in ([], [session(i) for i in range(1, 7)], {"kind": "app"}):
            body = body_with(COURSE)
            body["item_destinations"] = bad
            with (
                self.subTest(bad=bad),
                self.assertRaisesRegex(ValueError, "1 to 5 destinations"),
            ):
                parse(body)
        body = body_with_items(1)
        body["item_destinations"] = [
            {"kind": "external", "url": "https://evil.example/x"}
        ]
        with self.assertRaisesRegex(ValueError, r"item_destinations\[0\]"):
            parse(body)

    def test_flat_bodies_accept_a_destination_but_not_a_second_link(self):
        flat = {
            "user_id": USER,
            "category": "activity_nudges",
            "variant": "do_activity",
            "body": "Ready?",
            "notice_event_id": "$notice:x",
            "notice_room_id": "!dm:x",
        }
        self.assertIsNone(
            DeliverNotice._validate({**flat, "destination": COURSE}, HOSTS)
        )
        self.assertIn(
            "course_room_id",
            DeliverNotice._validate({**flat, "destination": {"kind": "course"}}, HOSTS),
        )
        self.assertIn(
            "structured",
            DeliverNotice._validate({**flat, "secondary_destination": COURSE}, HOSTS),
        )


class TestClaimedCourseDestinations(unittest.TestCase):
    """A claimed email's destinations are stored before the course exists (#936)."""

    def test_a_course_destination_may_leave_its_course_for_the_claim(self):
        hosts = ["calendar.app.google"]
        with self.assertRaises(ValueError):
            Destination.parse({"kind": "course"}, hosts)
        for kind in ("course", "dashboard"):
            with self.subTest(kind=kind):
                stored = Destination.parse({"kind": kind}, hosts, claimed_course=True)
                self.assertEqual(stored.as_request(), {"kind": kind})
                self.assertEqual(
                    stored.for_course("!new:x").compact(), {"k": kind, "c": "!new:x"}
                )
        named = Destination.parse(
            {"kind": "course", "course_room_id": "!old:x"}, hosts, claimed_course=True
        )
        self.assertEqual(named.for_course("!new:x").course_room_id, "!old:x")
        external = Destination.parse(
            {"kind": "external", "url": BOOKING}, hosts, claimed_course=True
        )
        self.assertIs(external.for_course("!new:x"), external)


class TestClickResolution(unittest.IsolatedAsyncioTestCase):
    def _token(self, **extra):
        payload = {
            "k": "click",
            "u": USER,
            "e": "$notice:x",
            "r": "!dm:x",
            "v": "do_activity",
        }
        payload.update(extra)
        return tokens.sign_token(SECRET, payload, now_ms=NOW_MS, ttl_ms=10_000)

    async def _click(self, api, token, config=None):
        handler = NoticeClick(api, config or _config())
        redirects = []
        with patch(
            "synapse_pangea_chat.notice_delivery.click.respond_with_redirect",
            new=lambda request, url, *a, **k: redirects.append(url.decode()),
        ):
            await handler._async_render_GET(_FakeRequest(args={b"t": [token.encode()]}))
        [redirect] = redirects
        return redirect

    async def test_each_kind_lands_where_the_client_expects(self):
        cases = {
            "app": ({"k": "app"}, "https://app.example.test/"),
            "activity": (
                {"k": "activity", "a": "act-1", "s": "!s:x"},
                "https://app.example.test/act-1?roomid=%21s%3Ax",
            ),
            "course": (
                {"k": "course", "c": "!course:x"},
                "https://app.example.test/?c=%21course%3Ax&left=course",
            ),
            "subscription": (
                {"k": "subscription"},
                "https://app.example.test/?right=settingspage:subscription",
            ),
            "external": ({"k": "external", "u": BOOKING}, BOOKING),
            "workspace": (
                {"k": "workspace", "p": "/?c=%21course%3Ax&left=practice"},
                "https://app.example.test/?c=%21course%3Ax&left=practice",
            ),
            # The dashboard's own id form: dots escaped, so its static export
            # does not reload the page (admin-dash src/lib/route-id.ts).
            "dashboard": (
                {"k": "dashboard", "c": "!course:pangea.chat"},
                "https://admin.pangea.chat/courses/%21course%3Apangea%2Echat/",
            ),
        }
        for kind, (compact, expected) in cases.items():
            with self.subTest(kind=kind):
                api = _api()
                redirect = await self._click(api, self._token(d=compact, l="cta"))
                self.assertEqual(redirect, expected)
                event = api.create_and_send_event_into_room.await_args.args[0]
                self.assertEqual(event["type"], "p.room.notice.opened")
                self.assertEqual(event["content"]["link"], "cta")
                self.assertEqual(event["content"]["destination_kind"], kind)
                self.assertEqual(event["content"]["notification_event_id"], "$notice:x")

    async def test_a_dashboard_link_on_this_server_carries_only_the_local_id(self):
        """The dashboard expands `/courses/<local>/` back to `!<local>:<its server>`
        (admin-dash src/lib/route-id.ts), so a course on this homeserver gets the
        short link; one elsewhere keeps the full id."""
        for course, expected in [
            (
                "!ITyaOLYFdEOOMJRNyB:pangea.chat",
                "https://admin.pangea.chat/courses/ITyaOLYFdEOOMJRNyB/",
            ),
            (
                "!course:matrix.org",
                "https://admin.pangea.chat/courses/%21course%3Amatrix%2Eorg/",
            ),
        ]:
            with self.subTest(course=course):
                api = _api()
                api.server_name = "pangea.chat"
                redirect = await self._click(
                    api, self._token(d={"k": "dashboard", "c": course}, l="cta")
                )
                self.assertEqual(redirect, expected)

    async def test_a_dashboard_link_without_a_course_opens_the_course_list(self):
        redirect = await self._click(_api(), self._token(d={"k": "dashboard"}, l="cta"))
        self.assertEqual(redirect, "https://admin.pangea.chat/courses")

    async def test_a_claim_mail_link_redirects_without_recording_an_open(self):
        """Claim mail is not a notice in the bot DM: its link carries no notice
        event, lands where it was signed for, and writes nothing."""
        api = _api()
        token = tokens.sign_token(
            SECRET,
            {
                "k": "click",
                "u": USER,
                "d": {"k": "dashboard", "c": "!course:x"},
                "l": "cta",
                "o": "claim_mail",
            },
            now_ms=NOW_MS,
            ttl_ms=10_000,
        )
        with self.assertNoLogs(
            "synapse.module.synapse_pangea_chat.notice_delivery.click", "WARNING"
        ):
            redirect = await self._click(api, token)
        self.assertEqual(redirect, "https://admin.pangea.chat/courses/%21course%3Ax/")
        api.create_and_send_event_into_room.assert_not_awaited()

    async def test_the_second_link_records_which_link_was_opened(self):
        api = _api()
        await self._click(
            api, self._token(d={"k": "course", "c": "!course:x"}, l="cta2")
        )
        content = api.create_and_send_event_into_room.await_args.args[0]["content"]
        self.assertEqual(
            (content["link"], content["destination_kind"]), ("cta2", "course")
        )

    async def test_an_item_link_records_which_item_was_opened(self):
        api = _api()
        await self._click(
            api,
            self._token(
                d={"k": "activity", "a": "activity-3", "s": "!s3:x"}, l="item3"
            ),
        )
        content = api.create_and_send_event_into_room.await_args.args[0]["content"]
        self.assertEqual(
            (content["link"], content["destination_kind"]), ("item3", "activity")
        )
        api = _api()
        await self._click(api, self._token(d={"k": "app"}, l="item9"))
        self.assertEqual(
            api.create_and_send_event_into_room.await_args.args[0]["content"]["link"],
            "cta",
        )

    async def test_an_external_host_no_longer_allowed_falls_back_home(self):
        api = _api()
        with self.assertLogs(
            "synapse.module.synapse_pangea_chat.notice_delivery.common", level="WARNING"
        ):
            redirect = await self._click(
                api,
                self._token(d={"k": "external", "u": BOOKING}),
                _config(notice_external_link_hosts=["admin.pangea.chat"]),
            )
        self.assertEqual(redirect, "https://app.example.test/")
        api.create_and_send_event_into_room.assert_awaited_once()

    async def test_links_issued_before_destinations_still_resolve(self):
        api = _api()
        redirect = await self._click(api, self._token(a="act-1", s="!s:x"))
        self.assertEqual(redirect, "https://app.example.test/act-1?roomid=%21s%3Ax")
        content = api.create_and_send_event_into_room.await_args.args[0]["content"]
        self.assertEqual(
            (content["link"], content["destination_kind"]), ("cta", "activity")
        )
        redirect = await self._click(_api(), self._token())
        self.assertEqual(redirect, "https://app.example.test/")

    async def test_a_tampered_destination_is_an_invalid_link(self):
        token = self._token(d={"k": "external", "u": BOOKING})
        payload, signature = token.split(".")
        forged = payload[:-2] + "AA." + signature
        self.assertEqual(await self._click(_api(), forged), "https://app.example.test/")


class TestSendEmailLinks(unittest.IsolatedAsyncioTestCase):
    def _handler(self, api):
        return DeliverNotice(api, _config(), _direct_push(0, 1))

    def _click_payload(self, url):
        token = parse_qs(urlsplit(url).query)["t"][0]
        return tokens.verify_token(SECRET, token, now_ms=NOW_MS)

    async def test_both_slots_are_replaced_with_their_own_signed_link(self):
        api = _api(
            threepids=[SimpleNamespace(medium="email", address="a@example.test")]
        )
        body = body_with(
            COURSE, {"kind": "external", "url": "https://calendar.app.google/a?b=1&c=2"}
        )
        req = NoticeRequest.parse(body, external_link_hosts=HOSTS)
        result = await self._handler(api)._send_email(
            body, user_id=USER, category="activity_nudges", req=req
        )
        self.assertEqual(result, {"sent": True, "reason": None})
        kwargs = (
            api._hs.get_send_email_handler.return_value.send_email.await_args.kwargs
        )
        text = kwargs["text"]
        self.assertNotIn("{{cta_url}}", text)
        self.assertNotIn("{{cta2_url}}", text)
        self.assertNotIn("{{cta2_url}}", kwargs["html"])
        links = [
            line.split(" ", 1)[1]
            for line in text.splitlines()
            if line.startswith(("Open ", "Book "))
        ]
        self.assertEqual(len(links), 2)
        primary, secondary = (self._click_payload(link) for link in links)
        self.assertEqual(primary["d"], {"k": "course", "c": "!course:x"})
        self.assertEqual(primary["l"], "cta")
        self.assertEqual(
            secondary["d"],
            {"k": "external", "u": "https://calendar.app.google/a?b=1&c=2"},
        )
        self.assertEqual(secondary["l"], "cta2")
        self.assertEqual(
            (primary["u"], primary["e"], primary["r"]),
            (USER, "$notice:test", "!dm:test"),
        )
        self.assertNotEqual(links[0], links[1])
        # Links are HTML-escaped in the html body, raw in the text body.
        self.assertIn(links[1].replace("&", "&amp;"), kwargs["html"])
        self.assertIn(links[1], text)

    async def test_each_item_slot_gets_its_own_signed_link_to_its_own_session(self):
        api = _api(
            threepids=[SimpleNamespace(medium="email", address="a@example.test")]
        )
        body = body_with_items(3)
        req = NoticeRequest.parse(body, external_link_hosts=HOSTS)
        result = await self._handler(api)._send_email(
            body, user_id=USER, category="activity_nudges", req=req
        )
        self.assertEqual(result, {"sent": True, "reason": None})
        kwargs = (
            api._hs.get_send_email_handler.return_value.send_email.await_args.kwargs
        )
        text = kwargs["text"]
        for i in range(1, 4):
            self.assertNotIn(f"{{{{item{i}_url}}}}", text)
            self.assertNotIn(f"{{{{item{i}_url}}}}", kwargs["html"])
        items = {
            line.split(" ", 1)[0]: self._click_payload(line.split(" ", 1)[1])
            for line in text.splitlines()
            if line.startswith("Join")
        }
        self.assertEqual(
            {k: (v["l"], v["d"]["a"], v["d"]["s"]) for k, v in items.items()},
            {
                f"Join{i}": (f"item{i}", f"activity-{i}", f"!s{i}:x")
                for i in range(1, 4)
            },
        )

    async def test_the_activity_link_shape_is_unchanged_without_destinations(self):
        api = _api(
            threepids=[SimpleNamespace(medium="email", address="a@example.test")]
        )
        body = {**request_body("email-only"), "session_room_id": "!s:x"}
        await self._handler(api)._send_email(
            body,
            user_id=USER,
            category="activity_nudges",
            req=NoticeRequest.parse(body),
        )
        text = api._hs.get_send_email_handler.return_value.send_email.await_args.kwargs[
            "text"
        ]
        [link] = [
            line.split(" ", 1)[1]
            for line in text.splitlines()
            if line.startswith("Open ")
        ]
        payload = self._click_payload(link)
        self.assertEqual((payload["a"], payload["s"]), ("activity-1", "!s:x"))
        self.assertEqual(
            payload["d"], {"k": "activity", "a": "activity-1", "s": "!s:x"}
        )
        self.assertEqual(payload["l"], "cta")
        self.assertNotIn("cta2", text)

    async def test_a_flat_body_takes_a_destination_too(self):
        api = _api(
            threepids=[SimpleNamespace(medium="email", address="a@example.test")]
        )
        body = {
            "user_id": USER,
            "category": "activity_nudges",
            "variant": "do_activity",
            "body": "Ready?",
            "notice_event_id": "$notice:x",
            "notice_room_id": "!dm:x",
            "destination": {"kind": "subscription"},
        }
        await self._handler(api)._send_email(
            body, user_id=USER, category="activity_nudges"
        )
        api._hs.get_send_email_handler.return_value.send_email.assert_awaited_once()


class TestSchedulePassThrough(unittest.IsolatedAsyncioTestCase):
    async def test_both_destinations_reach_the_eventual_send(self):
        api = _api()
        pool = SQLPool()
        self.addCleanup(pool.db.close)
        api._hs.get_datastores.return_value.main.db_pool = pool
        execute = AsyncMock(return_value={"channel": "email", "log_status": "complete"})
        queue = NoticeSchedule(api, execute, HOSTS)
        body = body_with(COURSE, {"kind": "external", "url": BOOKING})
        del body["notice_event_id"]
        body.update(
            scheduled_at=datetime.fromtimestamp(
                (NOW_MS + 60000) / 1000, timezone.utc
            ).isoformat(),
            sender_id="@admin:test",
            notice_content={"body": "Book a session", "check_in_type": "do_activity"},
        )
        await queue.enqueue(body)
        api._hs.get_clock.return_value.time_msec.return_value = NOW_MS + 60000
        await queue.run_due()
        sent = execute.await_args.args[0]
        self.assertEqual(sent["destination"], COURSE)
        self.assertEqual(
            sent["secondary_destination"], {"kind": "external", "url": BOOKING}
        )
        self.assertIn("{{cta2_url}}", sent["email"]["text"])

    async def test_enqueue_honours_the_configured_allowlist(self):
        api = _api()
        pool = SQLPool()
        self.addCleanup(pool.db.close)
        api._hs.get_datastores.return_value.main.db_pool = pool
        queue = NoticeSchedule(api, AsyncMock(), ["admin.pangea.chat"])
        body = body_with({"kind": "external", "url": BOOKING})
        del body["notice_event_id"]
        body.update(
            scheduled_at="2026-10-11T00:00:00+00:00",
            sender_id="@admin:test",
            notice_content={"body": "x"},
        )
        with self.assertRaises(ValueError):
            await queue.enqueue(body)


class TestConfig(unittest.TestCase):
    def test_default_and_custom_allowlist(self):
        base = {"cms_base_url": "x", "cms_service_api_key": "y"}
        config = PangeaChat.parse_config(base)
        self.assertEqual(
            config.notice_external_link_hosts,
            [
                "calendar.app.google",
                "admin.pangea.chat",
                "admin.staging.pangea.chat",
                "pangea.chat",
            ],
        )
        custom = PangeaChat.parse_config(
            {**base, "notice_external_link_hosts": [" Booking.Example "]}
        )
        self.assertEqual(custom.notice_external_link_hosts, ["booking.example"])
        for bad in ("calendar.app.google", [""], ["https://a.example/"], [1]):
            with (
                self.subTest(bad=bad),
                self.assertRaisesRegex(ValueError, "notice_external_link_hosts"),
            ):
                PangeaChat.parse_config({**base, "notice_external_link_hosts": bad})


class DashboardUrlTest(unittest.TestCase):
    """`dashboard_url`: the short form on this homeserver, the full id otherwise."""

    BASE = "https://admin.staging.pangea.chat/"

    def test_a_course_on_this_server_carries_only_the_local_id(self):
        self.assertEqual(
            dashboard_url(
                self.BASE,
                "!ITyaOLYFdEOOMJRNyB:staging.pangea.chat",
                "staging.pangea.chat",
            ),
            "https://admin.staging.pangea.chat/courses/ITyaOLYFdEOOMJRNyB/",
        )

    def test_a_dot_in_the_local_id_stays_escaped(self):
        self.assertEqual(
            dashboard_url(self.BASE, "!a.b:staging.pangea.chat", "staging.pangea.chat"),
            "https://admin.staging.pangea.chat/courses/a%2Eb/",
        )

    def test_a_server_name_with_a_port_works_the_same(self):
        self.assertEqual(
            dashboard_url(self.BASE, "!abc:localhost:8008", "localhost:8008"),
            "https://admin.staging.pangea.chat/courses/abc/",
        )

    def test_everything_else_keeps_the_full_id(self):
        cases = {
            # another server, and one whose name only ends the same
            "!abc:matrix.org": "%21abc%3Amatrix%2Eorg",
            "!abc:evilstaging.pangea.chat": "%21abc%3Aevilstaging%2Epangea%2Echat",
            # a room id with no server part (newer room versions)
            "!31hneApxJ_1o-63DmFrpeqnkFfWppnzWso1JvH3ogLM": "%2131hneApxJ_1o-63DmFrpeqnkFfWppnzWso1JvH3ogLM",
            # not a room id, and an empty local id
            "@ana:staging.pangea.chat": "%40ana%3Astaging%2Epangea%2Echat",
            "!:staging.pangea.chat": "%21%3Astaging%2Epangea%2Echat",
        }
        for room_id, segment in cases.items():
            with self.subTest(room_id=room_id):
                self.assertEqual(
                    dashboard_url(self.BASE, room_id, "staging.pangea.chat"),
                    f"https://admin.staging.pangea.chat/courses/{segment}/",
                )

    def test_without_a_server_name_the_full_id_is_kept(self):
        for server_name in (None, ""):
            with self.subTest(server_name=server_name):
                self.assertEqual(
                    dashboard_url(self.BASE, "!abc:staging.pangea.chat", server_name),
                    "https://admin.staging.pangea.chat/courses/%21abc%3Astaging%2Epangea%2Echat/",
                )

    def test_without_a_course_the_course_list_opens(self):
        self.assertEqual(
            dashboard_url(self.BASE, None, "staging.pangea.chat"),
            "https://admin.staging.pangea.chat/courses",
        )
