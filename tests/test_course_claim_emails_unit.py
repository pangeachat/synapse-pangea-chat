"""Unit tests for the claim emails: the first carries the claim link and nothing
for students, the share kit carries the class link and its QR code, and a
stalled send raises instead of hanging (create-course-space.instructions.md).
"""

import unittest
from typing import Any


class TestClaimEmailTemplates(unittest.TestCase):
    """The rendered emails: the first carries the claim link and nothing for
    students; the second carries the class link."""

    @staticmethod
    def _env() -> Any:
        import jinja2

        from synapse_pangea_chat.email_invite.course_claim_emails import (
            TEMPLATES_DIR,
        )

        return jinja2.Environment(
            loader=jinja2.FileSystemLoader(TEMPLATES_DIR),
            autoescape=jinja2.select_autoescape(["html"]),
        )

    def test_course_ready_carries_the_claim_link_and_no_class_code(self) -> None:
        env = self._env()
        for name in ("course_ready.html", "course_ready.txt"):
            with self.subTest(template=name):
                out = env.get_template(name).render(
                    app_name="Pangea Chat",
                    course_title="Spanish 1",
                    course_description="Lessons 1 to 6",
                    request_summary="Spanish 1 practice",
                    claim_url="https://app.pangea.chat/adm1nab",
                    claim_code="adm1nab",
                )
                self.assertIn("https://app.pangea.chat/adm1nab", out)
                self.assertIn("Spanish 1", out)
                self.assertNotIn("class code", out.lower())

    def test_course_ready_carries_only_the_link_and_says_the_tap_leads_to_sign_in(
        self,
    ) -> None:
        """No printed code and no store badges (decided 2026-10-09): the link is
        the only claim path in mail, and the email says the tap opens the app to
        create an account, so an app-less teacher is not surprised."""
        env = self._env()
        for name in ("course_ready.html", "course_ready.txt"):
            for claims_by_address in (True, False):
                with self.subTest(template=name, claims_by_address=claims_by_address):
                    out = env.get_template(name).render(
                        app_name="Pangea Chat",
                        course_title="Spanish 1",
                        course_description="",
                        request_summary=None,
                        claim_url="https://app.pangea.chat/adm1nab",
                        claim_code="adm1nab",
                        claims_by_address=claims_by_address,
                    )
                    words = " ".join(out.split())
                    self.assertIn("where you create your account", words)
                    without_link = out.replace("https://app.pangea.chat/adm1nab", "")
                    self.assertNotIn("adm1nab", without_link)
                    self.assertNotIn("course code", words.lower())
                    self.assertNotIn("apps.apple.com", out)
                    self.assertNotIn("play.google.com", out)

    def test_course_ready_matches_the_live_teacher_invite(self) -> None:
        """The teacher email proposed in client#10105: "Your course is ready",
        the invitation line, the cover when the request carried one, the title
        and the "Claim my course" button inside the card, one medium per email,
        no quote of the request, and the re-tap line for a teacher who
        installed the app first."""
        env = self._env()
        for image in ("https://cdn.example/cover.jpg", ""):
            with self.subTest(image=bool(image)):
                html = env.get_template("course_ready.html").render(
                    app_name="Pangea Chat",
                    course_title="Spanish 1",
                    course_description="Lessons 1 to 6",
                    request_summary=None,
                    claim_url="https://app.pangea.chat/adm1nab",
                    course_image_url=image,
                )
                flat = " ".join(html.split())
                self.assertIn("Your course is ready", flat)
                self.assertEqual(
                    ('<img src="https://cdn.example/cover.jpg"' in html), bool(image)
                )
                self.assertNotIn("<video", html)
                self.assertNotIn("youtube", html.lower())
                card = html[html.index("<table") : html.index("</table>")]
                self.assertIn("Spanish 1", card)
                self.assertIn(">Claim my course</a>", card)
                self.assertIn("Tap the button again after you sign in", flat)
                self.assertNotIn("Open your course", flat)
                self.assertNotIn("quest", flat.lower())
                text = env.get_template("course_ready.txt").render(
                    app_name="Pangea Chat",
                    course_title="Spanish 1",
                    course_description="",
                    request_summary=None,
                    claim_url="https://app.pangea.chat/adm1nab",
                    course_image_url=image,
                )
                self.assertIn("Claim my course:", text)
                self.assertIn("Tap the link again after you sign in", text)

    def test_course_ready_names_the_address_it_was_sent_to(self) -> None:
        """client#10105: a note names the address the course is linked to and
        says other sign-in options work; without an address there is no note."""
        env = self._env()
        for name in ("course_ready.html", "course_ready.txt"):
            for address in ("teacher@school.example", ""):
                with self.subTest(template=name, address=bool(address)):
                    out = env.get_template(name).render(
                        app_name="Pangea Chat",
                        course_title="Spanish 1",
                        course_description="",
                        claim_url="https://app.pangea.chat/adm1nab",
                        teacher_email=address,
                    )
                    words = " ".join(out.split())
                    self.assertIn("your invitation to claim the course", words)
                    self.assertEqual(
                        "Sign up with teacher@school.example" in words, bool(address)
                    )
                    self.assertEqual(
                        "You can also sign up with Apple, Google or another address"
                        in words,
                        bool(address),
                    )

    def test_course_claimed_sends_the_teacher_to_the_dashboard(self) -> None:
        """The module's own share kit (#936): the course on the dashboard and the
        Teacher Support calendar, and no class link, code or QR code."""
        env = self._env()
        for name in ("course_claimed.html", "course_claimed.txt"):
            with self.subTest(template=name):
                out = env.get_template(name).render(
                    app_name="Pangea Chat",
                    course_title="Spanish 1",
                    dashboard_url="https://hs.example/n?t=dash",
                    support_url="https://hs.example/n?t=help",
                )
                self.assertIn("Get ready for class", out)
                self.assertIn("Excellent! Spanish 1 is now yours.", out)
                self.assertIn("Add students", out)
                self.assertIn("Review the Pangea Chat safety features", out)
                self.assertIn("Tweak your curriculum", out)
                self.assertIn("Buy student seats to Pangea Pro", out)
                self.assertIn("https://hs.example/n?t=dash", out)
                self.assertIn("https://hs.example/n?t=help", out)
                self.assertNotIn("cid:", out)
                self.assertNotIn("class code", out.lower())
                self.assertNotIn("Apple Inc.", out)

    def test_html_escapes_request_text(self) -> None:
        out = (
            self._env()
            .get_template("course_ready.html")
            .render(
                app_name="Pangea Chat",
                course_title="<b>x</b>",
                course_description="",
                request_summary="<script>alert(1)</script>",
                claim_url="https://app.pangea.chat/adm1nab",
                claim_code="adm1nab",
            )
        )
        self.assertNotIn("<script>", out)
        self.assertNotIn("<b>x</b>", out)


class TestClaimEmailsCarryOnlyTheLink(unittest.IsolatedAsyncioTestCase):
    """The first email and a reminder carry the claim link and nothing else
    that claims: no printed code, no store links, no badge trademark line
    (decided 2026-10-09; create-course-space.instructions.md)."""

    async def test_ready_and_reminder_print_no_code_and_no_store_links(self) -> None:
        from unittest.mock import AsyncMock, MagicMock

        from synapse_pangea_chat.email_invite import course_claim_emails

        env = TestClaimEmailTemplates._env()
        api = MagicMock()
        api._hs.config.email.email_app_name = "Pangea Chat"
        api.read_templates.side_effect = lambda names, custom_template_directory: [
            env.get_template(name) for name in names
        ]
        mailer = course_claim_emails.CourseClaimMailer(api)
        send = AsyncMock()
        mailer._send = send  # type: ignore[method-assign]
        claim_url = "https://app.pangea.chat/adm1nab"
        claim_code = "adm1nab"

        for image in ("", "https://cdn.example/cover.jpg"):
            await mailer.send_course_ready(
                email_address="teacher@school.example",
                course_title="Spanish 1",
                course_description="",
                request_summary=None,
                claim_url=claim_url,
                claim_code=claim_code,
                course_image_url=image,
            )
        await mailer.send_course_reminder(
            email_address="teacher@school.example",
            subject="Your course is waiting",
            body="Open it to become its teacher.",
            cta_label="Open your course",
            claim_url=claim_url,
            claim_code=claim_code,
        )

        self.assertEqual(send.await_count, 3)
        self.assertEqual(
            send.await_args_list[0].kwargs["subject"], "Your course is ready: Spanish 1"
        )
        self.assertIn("cdn.example/cover.jpg", send.await_args_list[1].kwargs["html"])
        self.assertNotIn("cdn.example", send.await_args_list[0].kwargs["html"])
        for sent in send.await_args_list:
            for part in ("html", "text"):
                out = sent.kwargs[part]
                with self.subTest(subject=sent.kwargs["subject"], part=part):
                    self.assertIn(claim_url, out)
                    without_link = out.replace(claim_url, "")
                    self.assertNotIn(claim_code, without_link)
                    self.assertNotIn("course code", without_link.lower())
                    self.assertNotIn("apps.apple.com", out)
                    self.assertNotIn("play.google.com", out)
                    self.assertNotIn("trademark of Apple", out)


class TestMailerBound(unittest.IsolatedAsyncioTestCase):
    """Every claim email is bounded: Synapse's mailer does not time out a
    stalled SMTP transaction (course_claim_emails)."""

    async def test_a_stalled_send_raises_instead_of_hanging(self) -> None:
        from unittest.mock import MagicMock, patch

        from twisted.internet import defer

        from synapse_pangea_chat.email_invite import course_claim_emails

        api = MagicMock()
        api.read_templates.return_value = [MagicMock() for _ in range(7)]
        mailer = course_claim_emails.CourseClaimMailer(api)

        with patch.object(
            course_claim_emails,
            "timeout_deferred",
            return_value=defer.fail(defer.TimeoutError()),
        ) as bounded:
            with self.assertRaises(defer.TimeoutError):
                await mailer.send_course_ready(
                    email_address="teacher@school.example",
                    course_title="Spanish 1",
                    course_description="",
                    request_summary=None,
                    claim_url="https://app.pangea.chat/adm1nab",
                    claim_code="adm1nab",
                )

        self.assertEqual(
            bounded.call_args.kwargs["timeout"],
            course_claim_emails.SEND_TIMEOUT_SECONDS,
        )


class TestClaimedEmail(unittest.IsolatedAsyncioTestCase):
    """The email at the claim: the CMS's published copy with the module's links
    filled in, or the module's own template, sent through Synapse's own mailer,
    whose internals are checked here against the Synapse version the tests run."""

    def _mailer(self) -> tuple[Any, Any]:
        from unittest.mock import AsyncMock, MagicMock

        from synapse.handlers.send_email import SendEmailHandler

        from synapse_pangea_chat.email_invite import course_claim_emails

        hs = MagicMock()
        email_config = hs.config.email
        email_config.email_notif_from = "%(app)s <noreply@pangea.example>"
        email_config.email_smtp_host = "smtp.example"
        email_config.email_smtp_port = 25
        email_config.email_smtp_user = None
        email_config.email_smtp_pass = None
        email_config.require_transport_security = False
        email_config.enable_smtp_tls = True
        email_config.force_tls = False
        email_config.email_tlsname = None
        handler = SendEmailHandler(hs)
        sendmail = AsyncMock()
        handler._sendmail = sendmail  # type: ignore[method-assign]

        env = TestClaimEmailTemplates._env()
        api = MagicMock()
        api._hs.config.email.email_app_name = "Pangea Chat"
        api._hs.get_send_email_handler.return_value = handler
        api.read_templates.side_effect = lambda names, custom_template_directory: [
            env.get_template(name) for name in names
        ]
        return course_claim_emails.CourseClaimMailer(api), sendmail

    async def _send_claimed(self, copy: Any, **links: str) -> Any:
        import email
        from unittest.mock import patch

        from synapse_pangea_chat.email_invite import course_claim_emails

        mailer, sendmail = self._mailer()
        with patch.object(
            course_claim_emails,
            "timeout_deferred",
            side_effect=lambda deferred, timeout, clock: deferred,
        ):
            await mailer.send_course_claimed(
                email_address="teacher@school.example",
                course_title="Spanish 1 <A&B>",
                copy=copy,
                **links,
            )
        sendmail.assert_awaited_once()
        args = sendmail.await_args.args
        self.assertEqual(
            args[1:5],
            ("smtp.example", 25, "noreply@pangea.example", "teacher@school.example"),
        )
        return email.message_from_bytes(args[5])

    async def test_with_no_copy_the_module_template_goes(self) -> None:
        message = await self._send_claimed(
            None,
            cta_url="https://hs.example/n?t=dash",
            cta2_url="https://hs.example/n?t=help",
        )
        self.assertEqual(message["Subject"], "Get ready for class")
        types = [part.get_content_type() for part in message.walk()]
        self.assertEqual(types, ["multipart/alternative", "text/plain", "text/html"])
        html = message.get_payload()[1].get_payload(decode=True).decode()
        self.assertIn("https://hs.example/n?t=dash", html)
        self.assertIn("https://hs.example/n?t=help", html)
        self.assertIn("Spanish 1 &lt;A&amp;B&gt; is now yours", html)
        # The module's own email carries the tour too, above the button.
        self.assertIn('alt="A tour of the educator dashboard', html)
        self.assertLess(
            html.index("dashboard-tour.gif"), html.index('cta-button" href')
        )
        plain = message.get_payload()[0].get_payload(decode=True).decode()
        self.assertNotIn("dashboard-tour", plain)

    async def test_the_cms_copy_is_filled_escaped_and_laid_out_in_the_brand_email(
        self,
    ) -> None:
        from synapse_pangea_chat.email_invite.claim_email_copy import ClaimCopy

        message = await self._send_claimed(
            ClaimCopy(
                subject="Get set, {course_title}",
                html='<p>Welcome to <b>{course_title}</b>.</p>\n{dashboard_tour_html}\n<div class="cta-block"><a href="{cta_url}">Open dashboard</a></div>\n<p><a href="{cta2_url}">Book a call</a></p>',
                text="Welcome to {course_title}.\n\nOpen dashboard: {cta_url}\nCall: {cta2_url}",
            ),
            cta_url="https://hs.example/n?t=a&b=1",
            cta2_url="https://hs.example/n?t=help",
        )
        self.assertEqual(message["Subject"], "Get set, Spanish 1 <A&B>")
        plain = message.get_payload()[0].get_payload(decode=True).decode()
        html = message.get_payload()[1].get_payload(decode=True).decode()
        self.assertEqual(
            plain,
            "Welcome to Spanish 1 <A&B>.\n\nOpen dashboard: https://hs.example/n?t=a&b=1\nCall: https://hs.example/n?t=help",
        )
        # The copy's own HTML is kept; the values it is filled with are escaped once.
        self.assertIn("<p>Welcome to <b>Spanish 1 &lt;A&amp;B&gt;</b>.</p>", html)
        self.assertNotIn("&amp;amp;", html)
        # The call to action is the brand button, in the brand layout.
        self.assertIn(
            'class="cta-button" href="https://hs.example/n?t=a&amp;b=1"', html
        )
        self.assertIn(">Open dashboard</a>", html)
        self.assertIn('<a href="https://hs.example/n?t=help">Book a call</a>', html)
        self.assertIn("<title>Get set, Spanish 1 &lt;A&amp;B&gt;</title>", html)
        self.assertIn("Pangea Chat", html)
        # The dashboard tour is the module's markup, linked to the dashboard.
        self.assertIn(
            '<a href="https://hs.example/n?t=a&amp;b=1"><img src="https://assets.pangea.chat/email/dashboard-tour.gif"',
            html,
        )
        self.assertNotIn("dashboard-tour", plain)
        self.assertNotIn("{d", html + plain)
        self.assertNotIn("{c", html + plain)
        self.assertIsNone(message["List-Unsubscribe"])

    def test_the_transport_the_mailer_borrows_takes_what_it_passes(self) -> None:
        """``_sendmail`` is Synapse-internal: a rename or a changed keyword
        fails here rather than in a claimed teacher's inbox."""
        import inspect

        from synapse.handlers import send_email

        params = inspect.signature(send_email._sendmail).parameters
        for name in (
            "username",
            "password",
            "require_auth",
            "require_tls",
            "enable_tls",
            "force_tls",
            "tlsname",
        ):
            self.assertIn(name, params)


if __name__ == "__main__":
    unittest.main()
