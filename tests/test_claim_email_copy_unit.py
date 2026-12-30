"""The claim email's copy, read from the CMS at the claim (claim_email_copy.py)."""

from __future__ import annotations

import json
import unittest
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from synapse_pangea_chat.config import PangeaChatConfig
from synapse_pangea_chat.email_invite import claim_email_copy
from synapse_pangea_chat.email_invite.claim_email_copy import (
    TIMEOUT_SECONDS,
    ClaimCopy,
    ClaimCopyUnusable,
    ClaimEmailCopy,
    fill,
    html_parts,
    usable,
)
from synapse_pangea_chat.email_invite.course_claim_notice import NOTICE_LEASE_MS

EMAIL = {
    "subject": "Get ready, {course_title}",
    "html": '<p>{course_title}</p><div class="cta-block"><a href="{cta_url}">Open</a></div>',
    "text": "{course_title}\nOpen: {cta_url}\nCall: {cta2_url}",
}


def _doc(email: Any = EMAIL) -> bytes:
    return json.dumps(
        {"docs": [{"key": "course_invite/class_link", "copies": [{"email": email}]}]}
    ).encode()


def _reader(**config: Any) -> ClaimEmailCopy:
    settings = {
        "cms_base_url": "https://cms.example/cms/",
        "cms_service_api_key": "k",
        **config,
    }
    return ClaimEmailCopy(MagicMock(), PangeaChatConfig(**settings))


class TestRead(unittest.IsolatedAsyncioTestCase):
    async def _read(self, answer: Any, **config: Any) -> Any:
        request = AsyncMock(
            side_effect=answer if isinstance(answer, Exception) else None,
            return_value=answer,
        )
        self.deadlines: list[float] = []

        def no_wait(*, deferred: Any, timeout: float, clock: Any) -> Any:
            self.deadlines.append(timeout)
            return deferred

        with (
            patch.object(claim_email_copy, "cms_request", request),
            patch.object(claim_email_copy, "timeout_deferred", side_effect=no_wait),
        ):
            self.request = request
            return await _reader(**config).read()

    async def test_the_published_copy_is_asked_for_by_key_with_a_bound(self) -> None:
        copy = await self._read((200, _doc()))

        self.assertEqual(copy, ClaimCopy(**EMAIL))
        call = self.request.await_args
        assert call is not None
        args, kwargs = call.args, call.kwargs
        self.assertEqual(args[1], "GET")
        url = urlsplit(args[2])
        self.assertEqual(url.path, "/cms/api/engagement-copy")
        query = parse_qs(url.query)
        self.assertEqual(query["where[key][equals]"], ["course_invite/class_link"])
        # A document that only has a draft is never the email.
        self.assertEqual(query["where[_status][equals]"], ["published"])
        # One deadline over the request and its body, not the body alone.
        self.assertEqual(self.deadlines, [TIMEOUT_SECONDS])
        self.assertNotIn("timeout_seconds", kwargs)

    def test_the_read_is_bounded_well_inside_the_notices_lease(self) -> None:
        self.assertLess(TIMEOUT_SECONDS * 1000 * 10, NOTICE_LEASE_MS)

    async def test_with_no_cms_configured_nothing_is_asked(self) -> None:
        for config in ({"cms_base_url": ""}, {"cms_service_api_key": ""}):
            self.assertIsNone(await self._read((200, _doc()), **config))
            self.request.assert_not_awaited()

    async def test_a_cms_that_cannot_be_read_is_unusable_with_its_reason(self) -> None:
        for answer, reason in (
            (TimeoutError("slow"), "cms_unreachable_TimeoutError"),
            ((503, b""), "cms_answered_503"),
            ((200, b"<html>"), "cms_answered_non_json"),
            ((200, b"[]"), "cms_answer_not_a_listing"),
            ((200, b'{"docs": []}'), "no_published_copy"),
            ((200, b'{"docs": [{"copies": []}]}'), "no_email_copy"),
            ((200, _doc(None)), "no_email_copy"),
        ):
            with (
                self.subTest(reason=reason),
                self.assertRaises(ClaimCopyUnusable) as caught,
            ):
                await self._read(answer)
            self.assertEqual(caught.exception.reason, reason)


class TestUsable(unittest.TestCase):
    def test_copy_this_email_cannot_send_is_refused_by_reason(self) -> None:
        cases: tuple[tuple[dict[str, Any], str], ...] = (
            ({"text": " "}, "incomplete_email_copy"),
            ({"subject": None}, "incomplete_email_copy"),
            # The copy published before the dashboard-first email.
            (
                {"html": '<a href="{class_url}">x</a>', "text": "{class_url}"},
                "no_dashboard_link",
            ),
            ({"text": "{course_title}"}, "no_dashboard_link"),
            ({"html": EMAIL["html"] + "{first_name}"}, "unknown_placeholder"),
            ({"subject": "{cta_url}"}, "link_in_subject"),
            # The dashboard tour is an image: it has no place outside the HTML.
            (
                {"text": EMAIL["text"] + "{dashboard_tour_html}"},
                "unknown_placeholder",
            ),
            ({"subject": "{dashboard_tour_html}"}, "unknown_placeholder"),
            # A caller-rendered email's slot form would leave braces round the link.
            ({"html": '<a href="{{cta_url}}">x</a>'}, "double_braces"),
            ({"text": "Open: {cta_url} }}"}, "double_braces"),
            ({"html": EMAIL["html"] + "x" * 64_000}, "copy_too_long"),
            ({"subject": "s" * 201}, "copy_too_long"),
        )
        for change, reason in cases:
            with (
                self.subTest(change=change),
                self.assertRaises(ClaimCopyUnusable) as caught,
            ):
                usable({**EMAIL, **change})
            self.assertEqual(caught.exception.reason, reason)

    def test_the_second_link_is_optional(self) -> None:
        self.assertNotIn("{cta2_url}", EMAIL["html"])
        self.assertEqual(usable(EMAIL).html, EMAIL["html"])


class TestFill(unittest.TestCase):
    def test_values_are_literal_and_escaped_only_for_html(self) -> None:
        values = {"course_title": "A <b> & {cta_url}", "cta_url": "https://x/?a=1&b=2"}
        self.assertEqual(
            fill("{course_title} {cta_url} {other}", values, escape=False),
            "A <b> & {cta_url} https://x/?a=1&b=2 {other}",
        )
        self.assertEqual(
            fill('<a href="{cta_url}">{course_title}</a>', values, escape=True),
            '<a href="https://x/?a=1&amp;b=2">A &lt;b&gt; &amp; {cta_url}</a>',
        )

    def test_a_component_goes_in_as_the_modules_own_markup(self) -> None:
        from synapse_pangea_chat.email_invite.claim_email_copy import (
            DASHBOARD_TOUR_ALT,
            DASHBOARD_TOUR_SRC,
            dashboard_tour_html,
        )

        tour = dashboard_tour_html("https://x/?a=1&b=2")
        # The link is escaped once, and the image says what it is without loading.
        self.assertIn('<a href="https://x/?a=1&amp;b=2">', tour)
        self.assertIn(f'src="{DASHBOARD_TOUR_SRC}"', tour)
        self.assertIn(f'alt="{DASHBOARD_TOUR_ALT}"', tour)
        copy = usable({**EMAIL, "html": EMAIL["html"] + "{dashboard_tour_html}"})
        filled = fill(
            copy.html,
            {"cta_url": "https://x/?a=1&b=2", "course_title": "{dashboard_tour_html}"},
            escape=True,
            components={"dashboard_tour_html": tour},
        )
        # Markup as written, not escaped; a value that names the component stays text.
        self.assertEqual(filled.count(tour), 1)
        self.assertNotIn("&lt;img", filled)

    def test_each_call_to_action_becomes_a_button_part(self) -> None:
        html = '<p>a</p>\n<div class="cta-block">\n  <a href="https://x/1">Open <b>it</b></a>\n</div>\n<p>b</p>'
        self.assertEqual(
            html_parts(html),
            [
                {"html": "<p>a</p>\n"},
                {"url": "https://x/1", "label": "Open <b>it</b>"},
                {"html": "\n<p>b</p>"},
            ],
        )
        self.assertEqual(html_parts("<p>only</p>"), [{"html": "<p>only</p>"}])

    def test_a_block_that_is_not_one_link_stays_the_copys_own_html(self) -> None:
        block = '<div class="cta-block"><p>no link</p></div>'
        button = '<div class="cta-block"><a href="u">Go</a></div>'
        self.assertEqual(
            html_parts(block + button + '<div class="cta-block"><a href="x">open'),
            [
                {"html": block},
                {"url": "u", "label": "Go"},
                {"html": '<div class="cta-block"><a href="x">open'},
            ],
        )

    def test_malformed_copy_at_its_size_limit_is_laid_out_quickly(self) -> None:
        """The layout runs on the reactor, so its cost must not grow with the
        square of the copy: unclosed blocks at the size limit stay cheap."""
        import time

        limit = claim_email_copy.MAX_PART_CHARS["html"]
        for unit in (
            '<div class="cta-block"><a href="x">',
            '<div class="cta-block"><a href="x">y<b></div>',
            '<div class="cta-block">',
        ):
            html = unit * (limit // len(unit))
            started = time.perf_counter()
            html_parts(html)
            self.assertLess(time.perf_counter() - started, 0.5, unit)


if __name__ == "__main__":
    unittest.main()


class TestStalledCms(unittest.TestCase):
    """The real deadline over a CMS that sends its headers and then stalls."""

    def test_the_read_gives_up_at_its_deadline_and_closes_the_connection(
        self,
    ) -> None:
        from twisted.internet import defer
        from twisted.internet.testing import MemoryReactorClock

        from tests.test_cms_http_unit import _Response

        try:
            from synapse.util.clock import Clock
        except ImportError:  # the older Synapse pin
            from synapse.util import Clock  # type: ignore[attr-defined,no-redef]

        reactor: Any = MemoryReactorClock()
        try:
            clock = Clock(reactor, server_name="test")  # type: ignore[call-arg]
        except TypeError:
            clock = Clock(reactor)  # type: ignore[call-arg]
        response = _Response()
        response.code = 200  # type: ignore[attr-defined]
        api = MagicMock()
        api.http_client.request = MagicMock(return_value=defer.succeed(response))
        api._hs.get_clock.return_value = clock
        reader = ClaimEmailCopy(
            api,
            PangeaChatConfig(
                cms_base_url="https://cms.example/cms", cms_service_api_key="k"
            ),
        )
        out: list[Any] = []
        # Read from the sentinel context; the background process is notify_soon's.
        defer.ensureDeferred(reader.read()).addBoth(out.append)
        response.protocol.dataReceived(b'{"docs": [')
        self.assertEqual(out, [])
        reactor.advance(TIMEOUT_SECONDS)
        self.assertEqual(len(out), 1)
        self.assertIsInstance(out[0].value, ClaimCopyUnusable)
        self.assertEqual(out[0].value.reason, "cms_unreachable_TimeoutError")
        response.connection.loseConnection.assert_called_once_with()
