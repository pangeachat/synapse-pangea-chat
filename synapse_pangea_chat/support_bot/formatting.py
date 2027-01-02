"""The formatted form of a reply: bold, short lists, line breaks and links.

Synapse stores a message's HTML as sent, and the app opens any link that is not
a web address directly, so what the handler sent is cut down here as well. What
the handler writes (its reply_format.py) must come through unchanged.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import bleach

ALLOWED_TAGS = frozenset({"a", "b", "strong", "br", "p", "ul", "ol", "li"})


def _is_link(tag: str, name: str, value: str) -> bool:
    """A web page, or the support address. "//host" has no scheme for the
    sanitizer to refuse."""
    return name == "href" and value.lower().startswith(("https://", "mailto:"))


def _is_start(tag: str, name: str, value: str) -> bool:
    """The number a list goes on from after a sentence interrupted it."""
    return name == "start" and value.isascii() and value.isdigit()


def safe_html(raw: str) -> Optional[str]:
    """``raw`` with every other tag and attribute dropped and its words kept,
    or None when it says nothing."""
    html: str = bleach.clean(
        raw,
        tags=ALLOWED_TAGS,
        attributes={"a": _is_link, "ol": _is_start},
        protocols={"https", "mailto"},
        strip=True,
    ).strip()
    says = bleach.clean(html, tags=(), strip=True).strip()
    return html if says else None


def formatted_content(html: Optional[str]) -> Dict[str, Any]:
    """What a message carries besides its plain ``body``."""
    if html is None:
        return {}
    return {"format": "org.matrix.custom.html", "formatted_body": html}
