"""The claim email's words, read from the CMS when a course is claimed.

The email an educator gets on claiming a requested course is the published
``course_invite/class_link`` document of the CMS ``engagement-copy`` collection,
so its wording changes with a publish there and no module release. It is read at
the claim, never stored with an invitation: every claim sends the copy published
at that moment, whenever its course was delivered.

The copy's placeholders are the engagement copy library's own form, a name in
single braces: ``{course_title}``, ``{cta_url}`` (the course on the dashboard)
and ``{cta2_url}`` (the Teacher Support calendar). The module fills them and
decides where the links go; the copy decides the words. ``{dashboard_tour_html}``
is a named component, HTML only: the animated tour of the dashboard, linked to
the course there. The copy places it; the module owns its markup, so the copy
stays prose.

The read is bounded and happens in the claim notice's background send, not in
the claim request. When the CMS is unreachable, or the published copy is not one
this email can send (no dashboard link, a placeholder the module cannot fill),
``read`` raises ``ClaimCopyUnusable`` and the caller sends the module's own
template: the educator is never left without the email.
"""

from __future__ import annotations

import json
import re
from html import escape as html_escape
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

import attr
from synapse.logging.context import make_deferred_yieldable, run_in_background
from synapse.module_api import ModuleApi
from synapse.util.async_helpers import timeout_deferred

from synapse_pangea_chat.cms_http import cms_request, service_headers
from synapse_pangea_chat.config import PangeaChatConfig

COPY_KEY = "course_invite/class_link"
#: One deadline for the whole read, the request and its body together.
TIMEOUT_SECONDS = 10
MAX_BYTES = 256_000
#: The most this email's copy may hold. The copy is laid out on the reactor, so
#: its size is bounded before anything scans it.
MAX_PART_CHARS = {"subject": 200, "html": 64_000, "text": 32_000}

COURSE_TITLE = "course_title"
CTA_URL = "cta_url"
CTA2_URL = "cta2_url"
DASHBOARD_TOUR_HTML = "dashboard_tour_html"
#: What the module can fill. A copy naming anything else is not sent.
KNOWN_PLACEHOLDERS = frozenset({COURSE_TITLE, CTA_URL, CTA2_URL})
#: Components the module lays out itself. They exist only in the HTML part.
HTML_COMPONENTS = frozenset({DASHBOARD_TOUR_HTML})
DASHBOARD_TOUR_SRC = "https://assets.pangea.chat/email/dashboard-tour.gif"
#: Shown in place of the image by a mail client that does not load images.
DASHBOARD_TOUR_ALT = (
    "A tour of the educator dashboard: sessions, roster, curriculum, "
    "progress and safety"
)
_PLACEHOLDER = re.compile(r"\{([A-Za-z0-9_]+)\}")
#: A call to action as the copy library writes it: one link in a ``cta-block``.
_CTA_OPEN = '<div class="cta-block">'
_CTA_CLOSE = "</div>"
_CTA_LINK = re.compile(r'\s*<a href="([^"]*)"[^>]*>([^<]*(?:<(?!/a>)[^<]*)*)</a>\s*')


class ClaimCopyUnusable(Exception):
    """The CMS copy could not be read or cannot be sent as this email. ``reason``
    is a short code, never the copy's text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@attr.s(auto_attribs=True, frozen=True)
class ClaimCopy:
    subject: str
    html: str
    text: str


def placeholders(template: str) -> set[str]:
    return set(_PLACEHOLDER.findall(template))


def dashboard_tour_html(cta_url: str) -> str:
    """The dashboard tour as the email shows it: the animation, centered and
    linked to the course on the dashboard. The first frame is what a client that
    does not animate shows, and the alt text what one that loads no images shows."""
    return (
        '<p style="margin: 0 0 20px; text-align: center">'
        f'<a href="{html_escape(cta_url, quote=True)}">'
        f'<img src="{DASHBOARD_TOUR_SRC}" alt="{DASHBOARD_TOUR_ALT}" width="520" '
        'style="display: block; width: 100%; max-width: 520px; height: auto; '
        'margin: 0 auto; border: 1px solid #e8e1f5; border-radius: 12px" />'
        "</a></p>"
    )


def fill(
    template: str,
    values: Dict[str, str],
    *,
    escape: bool,
    components: Optional[Dict[str, str]] = None,
) -> str:
    """Literal replacement of the known placeholders, the values escaped for
    HTML when ``escape``. ``components`` are the module's own markup and go in
    as they are. The copy is never evaluated as a template, and what is filled
    in is not scanned again."""

    def value(match: "re.Match[str]") -> str:
        name = match.group(1)
        if components and name in components:
            return components[name]
        if name not in values:
            return match.group(0)
        return html_escape(values[name], quote=True) if escape else values[name]

    return _PLACEHOLDER.sub(value, template)


def html_parts(html: str) -> List[Dict[str, str]]:
    """The copy's HTML, already filled, as the pieces the brand layout renders:
    passages of the copy's own HTML, and each call to action as a button. One
    pass over the text; a block that is not one link is left as the copy's HTML."""
    parts: List[Dict[str, str]] = []
    position = 0
    while True:
        start = html.find(_CTA_OPEN, position)
        end = html.find(_CTA_CLOSE, start) if start != -1 else -1
        if end == -1:
            break
        link = _CTA_LINK.fullmatch(html, start + len(_CTA_OPEN), end)
        if link is None:
            # Not a lone link: keep it as written and look on from its end.
            end += len(_CTA_CLOSE)
            parts.append({"html": html[position:end]})
            position = end
            continue
        if start > position:
            parts.append({"html": html[position:start]})
        parts.append({"url": link.group(1), "label": link.group(2).strip()})
        position = end + len(_CTA_CLOSE)
    if position < len(html):
        parts.append({"html": html[position:]})
    return parts


def usable(email: Any) -> ClaimCopy:
    """The copy as this email can send it, or ``ClaimCopyUnusable``."""
    if not isinstance(email, dict):
        raise ClaimCopyUnusable("no_email_copy")
    parts: Dict[str, str] = {}
    for name in ("subject", "html", "text"):
        part = email.get(name)
        if not isinstance(part, str) or not part.strip():
            raise ClaimCopyUnusable("incomplete_email_copy")
        if len(part) > MAX_PART_CHARS[name]:
            raise ClaimCopyUnusable("copy_too_long")
        if "{{" in part or "}}" in part:
            # The slot form of a caller-rendered email, not the copy library's:
            # filling it would leave a brace around every link.
            raise ClaimCopyUnusable("double_braces")
        parts[name] = part
    for name in ("html", "text"):
        if CTA_URL not in placeholders(parts[name]):
            # The copy published before the dashboard-first email links the class,
            # not the dashboard: it is not this email.
            raise ClaimCopyUnusable("no_dashboard_link")
    for name, part in parts.items():
        known = KNOWN_PLACEHOLDERS | (HTML_COMPONENTS if name == "html" else set())
        if placeholders(part) - known:
            raise ClaimCopyUnusable("unknown_placeholder")
    if placeholders(parts["subject"]) - {COURSE_TITLE}:
        raise ClaimCopyUnusable("link_in_subject")
    return ClaimCopy(subject=parts["subject"], html=parts["html"], text=parts["text"])


class ClaimEmailCopy:
    def __init__(self, api: ModuleApi, config: PangeaChatConfig) -> None:
        self._http = api.http_client
        self._clock = api._hs.get_clock()
        self._configured = bool(config.cms_base_url and config.cms_service_api_key)
        query = urlencode(
            {
                "where[key][equals]": COPY_KEY,
                "where[_status][equals]": "published",
                "limit": "1",
                "depth": "0",
            }
        )
        self._url = config.cms_base_url.rstrip("/") + "/api/engagement-copy?" + query
        self._headers = service_headers(config.cms_service_api_key)

    async def read(self) -> Optional[ClaimCopy]:
        """The published copy; None when the module has no CMS configured (a local
        or test server), where the module's own template is the email. Raises
        ``ClaimCopyUnusable`` for a CMS that could not be read or copy that
        cannot be sent."""
        if not self._configured:
            # silent-ok: no CMS is configured, so there is no copy to read
            return None
        try:
            # One deadline over the request and its body: ``cms_request`` alone bounds
            # only the body, behind the HTTP client's own longer wait for the headers.
            code, raw = await make_deferred_yieldable(
                timeout_deferred(
                    deferred=run_in_background(
                        cms_request,
                        self._http,
                        "GET",
                        self._url,
                        self._headers,
                        max_bytes=MAX_BYTES,
                    ),
                    timeout=TIMEOUT_SECONDS,
                    clock=self._clock,
                )
            )
        except Exception as error:  # noqa: BLE001
            raise ClaimCopyUnusable(
                f"cms_unreachable_{type(error).__name__}"
            ) from error
        if code != 200:
            raise ClaimCopyUnusable(f"cms_answered_{code}")
        try:
            payload: Any = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as error:
            raise ClaimCopyUnusable("cms_answered_non_json") from error
        docs = payload.get("docs") if isinstance(payload, dict) else None
        if not isinstance(docs, list):
            raise ClaimCopyUnusable("cms_answer_not_a_listing")
        if not docs or not isinstance(docs[0], dict):
            raise ClaimCopyUnusable("no_published_copy")
        copies = docs[0].get("copies")
        if (
            not isinstance(copies, list)
            or not copies
            or not isinstance(copies[0], dict)
        ):
            raise ClaimCopyUnusable("no_email_copy")
        # The first copy is the notice's default (the collection's own rule).
        return usable(copies[0].get("email"))
