"""The two emails of a requested course's claim (knock-with-code, "Claiming a course").

1. Course ready: sent by ``create_course_space`` to the requesting address. It
   carries the claim once, as a link behind a button, says the tap leads to
   sign-up or log-in, and carries nothing that belongs with students. No
   printed code and no store badges (decided 2026-10-09): a teacher who
   installs the app first claims by signing in with the requesting address.
2. Course claimed: sent once the admin code is used, to the claiming account's
   confirmed address, or to the requesting address (or the delivery address the
   caller last gave) when it has none. Its words are the copy published in the CMS at that moment
   (``claim_email_copy``), or the module's own template when that copy cannot
   be read; its links are the module's: the course on the dashboard and the
   Teacher Support calendar.
3. Claim reminder: sent on a server admin's request to a course not yet
   claimed, with a new claim link carried as the first email carries it. The
   caller renders its words, so it does not change when the message catalog's
   templates arrive.

Both go through Synapse's own mail path (the homeserver's ``email`` config), and
the templates ship inside the package, as the notice emails' do.

Every send is bounded by ``SEND_TIMEOUT_SECONDS``. Synapse's mailer bounds the
SMTP connection but not the transaction, so a server that accepts and then
stalls would otherwise hold the caller forever: the create request without its
room id, the claim notice past its lease. The bound ends the wait; it cannot
abort a transaction Synapse's mailer has already started, so a send given up on
may still deliver later.
"""

from __future__ import annotations

import email.utils
import os
import re
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape as html_escape
from typing import Any, Optional
from urllib.parse import urlsplit

from synapse.logging.context import make_deferred_yieldable, run_in_background
from synapse.module_api import ModuleApi
from synapse.util.async_helpers import timeout_deferred

from synapse_pangea_chat.email_invite.claim_email_copy import (
    COURSE_TITLE,
    CTA2_URL,
    CTA_URL,
    DASHBOARD_TOUR_HTML,
    ClaimCopy,
    dashboard_tour_html,
    html_parts,
)
from synapse_pangea_chat.email_invite.claim_email_copy import fill as fill_copy

TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")

MAX_SUBJECT_TITLE_LENGTH = 100

#: How long a send may take before the caller stops waiting.
SEND_TIMEOUT_SECONDS = 120


def _subject_title(title: str) -> str:
    # A Subject header cannot carry line breaks.
    return " ".join(title.split())[:MAX_SUBJECT_TITLE_LENGTH]


def _claim_template_vars(claim_url: str, claim_code: str) -> dict[str, str]:
    # The code is accepted for the callers' sake and never rendered
    # (decided 2026-10-09): the link is the only claim path in mail.
    del claim_code
    return {"claim_url": claim_url}


CLAIM_SLOT = "{{cta_url}}"
RENDERED_SLOTS = (CLAIM_SLOT, "{{receiving_reason}}", "{{postal_address}}")
#: A pre-claim email has no account to refuse from; the request record is its refusal store.
FORBIDDEN_SLOTS = ("{{unsubscribe_url}}", "{{cta2_url}}")


def validate_rendered(html: str, text: str) -> str | None:
    """Why a caller-rendered reminder is refused, or None: both parts carry the
    claim slot and neither carries a slot this mail cannot fill."""
    for part, name in ((html, "html"), (text, "text")):
        if CLAIM_SLOT not in part:
            return f"{name} must contain {CLAIM_SLOT}"
        for slot in FORBIDDEN_SLOTS:
            if slot in part:
                return f"{name} must not contain {slot}: pre-claim mail carries no refusal link and one call to action"
    return None


#: The longest unsubscribe link a caller may give.
UNSUBSCRIBE_URL_MAX = 2048


def unsubscribe_url_problem(url: Any, html: str, text: str) -> str | None:
    """Why a caller's unsubscribe link is refused, or None. It is an https link the
    caller wrote into both parts itself, so the headers and the visible link agree
    (engagement notices.instructions.md, "What every send carries")."""
    if not isinstance(url, str) or len(url) > UNSUBSCRIBE_URL_MAX:
        return f"unsubscribe_url must be a string of at most {UNSUBSCRIBE_URL_MAX} characters"
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or any(c in url for c in "<>\r\n ")
    ):
        return "unsubscribe_url must be an https link"
    if url not in html and html_escape(url, quote=True) not in html:
        return "html must show the unsubscribe_url"
    if url not in text:
        return "text must show the unsubscribe_url"
    return None


def list_unsubscribe_headers(url: str | None) -> dict[str, str]:
    """The one-click unsubscribe headers (RFC 8058) for a caller's unsubscribe link."""
    if not url:
        return {}
    return {
        "List-Unsubscribe": f"<{url}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }


def build_message(
    *,
    from_string: str,
    email_address: str,
    subject: str,
    html: str,
    text: str,
    headers: dict[str, str],
) -> bytes:
    """The message Synapse's mailer would build, with extra ``headers``."""
    message = MIMEMultipart("alternative")
    # The headers Synapse's own mailer sets (synapse.handlers.send_email).
    message["Subject"] = subject
    message["From"] = from_string
    message["To"] = email_address
    message["Date"] = email.utils.formatdate()
    message["Message-ID"] = email.utils.make_msgid()
    message["Auto-Submitted"] = "auto-generated"
    message["X-Auto-Response-Suppress"] = "All"
    for name, value in headers.items():
        message[name] = value
    message.attach(MIMEText(text, "plain", "utf-8"))
    message.attach(MIMEText(html, "html", "utf-8"))
    return message.as_string().encode("utf8")


def fill_claim_slots(
    html: str, text: str, *, claim_url: str, receiving_reason: str, postal_address: str
) -> tuple[str, str]:
    """Literal replacement of the slots, the values escaped in the HTML."""
    values = {
        CLAIM_SLOT: claim_url,
        "{{receiving_reason}}": receiving_reason,
        "{{postal_address}}": postal_address,
    }
    for slot, value in values.items():
        html = html.replace(slot, html_escape(value, quote=True))
        text = text.replace(slot, value)
    return html, text


def reminder_paragraphs(body: str) -> list[str]:
    """A reminder body's paragraphs: separated by a blank line, each with its
    own line breaks folded into spaces."""
    blocks = [" ".join(block.split()) for block in re.split(r"\n\s*\n", body)]
    return [block for block in blocks if block]


class CourseClaimMailer:
    def __init__(self, api: ModuleApi, postal_address: str = "") -> None:
        hs: Any = api._hs
        self._send_email_handler = hs.get_send_email_handler()
        self._clock = hs.get_clock()
        self._app_name = hs.config.email.email_app_name
        # The sender's postal address for a caller-rendered email's footer slot
        # (the same value notice emails carry).
        self._postal_address = postal_address
        [
            self._ready_html,
            self._ready_text,
            self._claimed_html,
            self._claimed_text,
            self._claimed_cms_html,
            self._reminder_html,
            self._reminder_text,
        ] = api.read_templates(
            [
                "course_ready.html",
                "course_ready.txt",
                "course_claimed.html",
                "course_claimed.txt",
                "course_claimed_cms.html",
                "course_reminder.html",
                "course_reminder.txt",
            ],
            custom_template_directory=TEMPLATES_DIR,
        )

    async def send_course_ready(
        self,
        *,
        email_address: str,
        course_title: str,
        course_description: str,
        request_summary: Optional[str],
        claim_url: str,
        claim_code: str,
        claims_by_address: bool = False,
        course_image_url: str = "",
    ) -> None:
        """The module's own course-ready email, worded like the teacher email
        proposed in client#10105 (its course claim prototype): the invitation
        line, a note naming the address it was sent to, and the course card
        with the current cover when the request carried one and "Claim my
        course" inside it. ``request_summary`` is accepted for the
        callers' sake and not shown, because the live copy does not quote it. ``claims_by_address`` is accepted for
        the callers' sake; the email no longer varies by it, because the link
        is the only claim path in mail and the re-tap line covers every
        sign-in address."""
        del claims_by_address
        template_vars = {
            "app_name": self._app_name,
            "course_title": course_title,
            "course_description": course_description,
            "request_summary": request_summary,
            "teacher_email": email_address,
            "course_image_url": course_image_url,
            **_claim_template_vars(claim_url, claim_code),
        }
        await self._send(
            email_address=email_address,
            subject=f"Your course is ready: {_subject_title(course_title)}",
            app_name=self._app_name,
            html=self._ready_html.render(**template_vars),
            text=self._ready_text.render(**template_vars),
        )

    async def send_course_claimed(
        self,
        *,
        email_address: str,
        course_title: str,
        cta_url: str,
        cta2_url: str,
        copy: ClaimCopy | None = None,
    ) -> None:
        """The email at the claim. Its words are ``copy``, the CMS's published
        copy, with its placeholders filled by literal replacement (never
        evaluated as a template) and laid out in the brand email; with no
        ``copy`` it is the module's own template. ``cta_url`` and ``cta2_url``
        are the signed links, already made for this claim: the course on the
        dashboard and the Teacher Support calendar."""
        if copy is not None:
            values = {
                COURSE_TITLE: course_title,
                CTA_URL: cta_url,
                CTA2_URL: cta2_url,
            }
            subject = _subject_title(
                fill_copy(copy.subject, {COURSE_TITLE: course_title}, escape=False)
            )
            await self._send(
                email_address=email_address,
                subject=subject,
                app_name=self._app_name,
                html=self._claimed_cms_html.render(
                    app_name=self._app_name,
                    title=subject,
                    parts=html_parts(
                        fill_copy(
                            copy.html,
                            values,
                            escape=True,
                            components={
                                DASHBOARD_TOUR_HTML: dashboard_tour_html(cta_url)
                            },
                        )
                    ),
                ),
                text=fill_copy(copy.text, values, escape=False),
            )
            return
        template_vars = {
            "app_name": self._app_name,
            "course_title": course_title,
            "dashboard_url": cta_url,
            "support_url": cta2_url,
            "dashboard_tour_html": dashboard_tour_html(cta_url),
        }
        await self._send(
            email_address=email_address,
            subject="Get ready for class",
            app_name=self._app_name,
            html=self._claimed_html.render(**template_vars),
            text=self._claimed_text.render(**template_vars),
        )

    async def send_course_reminder(
        self,
        *,
        email_address: str,
        subject: str,
        body: str,
        cta_label: str,
        claim_url: str,
        claim_code: str,
        html: str | None = None,
        text: str | None = None,
        receiving_reason: str | None = None,
        unsubscribe_url: str | None = None,
    ) -> None:
        """The reminder around the caller's body in the module's template, or,
        when the caller rendered the whole email (``html`` and ``text`` with
        the ``{{cta_url}}`` slot), that email with the claim link and the
        footer slots filled by literal replacement. Caller content is never
        evaluated as a template. A caller's ``unsubscribe_url``, already written
        into its email, adds the one-click unsubscribe headers."""
        if html is not None and text is not None:
            rendered_html, rendered_text = fill_claim_slots(
                html,
                text,
                claim_url=claim_url,
                receiving_reason=receiving_reason or "",
                postal_address=self._postal_address,
            )
        else:
            template_vars = {
                "app_name": self._app_name,
                "subject": subject,
                "paragraphs": reminder_paragraphs(body),
                "cta_label": cta_label,
                **_claim_template_vars(claim_url, claim_code),
            }
            rendered_html = self._reminder_html.render(**template_vars)
            rendered_text = self._reminder_text.render(**template_vars)
        await self._send(
            email_address=email_address,
            subject=_subject_title(subject),
            app_name=self._app_name,
            html=rendered_html,
            text=rendered_text,
            headers=list_unsubscribe_headers(unsubscribe_url),
        )

    async def _send(
        self,
        *,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> None:
        if headers:
            # Synapse's send_email takes no extra headers.
            sending = run_in_background(self._send_built, headers=headers, **kwargs)
        else:
            sending = run_in_background(self._send_email_handler.send_email, **kwargs)
        await make_deferred_yieldable(
            timeout_deferred(
                deferred=sending, timeout=SEND_TIMEOUT_SECONDS, clock=self._clock
            )
        )

    async def _send_built(
        self,
        *,
        email_address: str,
        subject: str,
        app_name: str,
        html: str,
        text: str,
        headers: dict[str, str],
    ) -> None:
        """Synapse's ``send_email`` sends only text and HTML, so a message with
        extra headers is built here and handed to the same handler's SMTP
        transport and settings: the same sender, stream and headers. Those are
        Synapse internals, not module API; the unit tests check them against
        the Synapse version they run."""
        handler = self._send_email_handler
        try:
            from_string = handler._from % {"app": app_name}
        except (KeyError, TypeError):
            from_string = handler._from
        raw_from = email.utils.parseaddr(from_string)[1]
        raw_to = email.utils.parseaddr(email_address)[1]
        if raw_to == "":
            raise RuntimeError("Invalid 'to' address")
        message = build_message(
            from_string=from_string,
            email_address=email_address,
            subject=subject,
            html=html,
            text=text,
            headers=headers,
        )
        await handler._sendmail(
            handler._reactor,
            handler._smtp_host,
            handler._smtp_port,
            raw_from,
            raw_to,
            message,
            username=handler._smtp_user,
            password=handler._smtp_pass,
            require_auth=handler._smtp_user is not None,
            require_tls=handler._require_transport_security,
            enable_tls=handler._enable_tls,
            force_tls=handler._force_tls,
            tlsname=handler._tlsname,
        )
