"""Shared plumbing for the notice-delivery endpoints: secrets, URLs, the clock."""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any, Dict, Iterable, Optional
from urllib.parse import quote, urlencode, urlsplit

from synapse.module_api import ModuleApi

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

logger = logging.getLogger("synapse.module.synapse_pangea_chat.notice_delivery.common")

#: Where a notice link may land: ``app`` the World map, ``activity`` an activity (and its
#: session), ``course`` a course's card, ``subscription`` the subscription settings page,
#: ``workspace`` any path in the client's workspace URL grammar, ``external`` an https page
#: on a ``notice_external_link_hosts`` host, and ``dashboard`` the educator dashboard: the
#: course's page, or the course list when no course is named. A claim email's ``course`` or
#: ``dashboard`` destination may leave its course out for the claim to fill
#: (``Destination.parse`` with ``claimed_course``).
DESTINATION_KINDS = (
    "app",
    "activity",
    "course",
    "subscription",
    "external",
    "workspace",
    "dashboard",
)
#: A workspace path is relative to the app: it starts with a single slash and never names a scheme or host.
WORKSPACE_PATH_MAX = 1024
#: The client's panel token for the subscription settings page: a
#: `settingspage` panel whose param is the `subscription` subpage
#: (client routing.instructions.md, "Reading a workspace URL").
SUBSCRIPTION_PANEL_TOKEN = "settingspage:subscription"


TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")

CLICK_PATH = "_synapse/client/pangea/v1/n"
UNSUBSCRIBE_PATH = "_synapse/client/pangea/v1/unsubscribe"

TOKEN_KIND_CLICK = "click"
#: A click token's origin when the link was not sent as a notice in the bot DM (the claim
#: mail): there is no notice event to record an open against, so none is attempted.
CLICK_ORIGIN_CLAIM_MAIL = "claim_mail"
#: The most item links one email may carry: a list of up to five things, each its own
#: signed link (the learner funnel's open-sessions roundup lists up to five sessions).
MAX_ITEM_LINKS = 5
#: Every name a click token may give its link: the call to action, the second one, and
#: each item of a list. An open records which one was clicked.
LINK_NAMES = frozenset(
    {"cta", "cta2", *(f"item{i}" for i in range(1, MAX_ITEM_LINKS + 1))}
)


def item_slot(i: int) -> str:
    """The slot the caller's copy carries for the ``i``th item link (1-based)."""
    return "{{item%d_url}}" % i


TOKEN_KIND_UNSUBSCRIBE = "unsub"

CATEGORY_LABELS = {
    "activity_nudges": "activity reminders",
    "suggestions": "conversation and course suggestions",
    "onboarding_nudges": "getting-started tips",
    "trial_marketing": "trial and discount offers",
    "teacher_setup": "course setup reminders",
    "weekly_class_report": "the weekly class report",
    "class_messages": "messages from your teacher",
    "missed_message": "missed-message emails",
    "course_invite": "course invitations",
    "campaigns": "product updates",
}


def category_label(category: str) -> str:
    return CATEGORY_LABELS.get(category, category.replace("_", " "))


def token_secret(api: ModuleApi, config: "PangeaChatConfig") -> Optional[bytes]:
    """The HMAC key for signed links: the module's own secret if configured,
    else the homeserver's macaroon secret, which every deployment already has."""
    configured = getattr(config, "notice_token_secret", None)
    if isinstance(configured, str) and configured.strip():
        return configured.encode("utf-8")
    fallback = getattr(api._hs.config.key, "macaroon_secret_key", None)
    if isinstance(fallback, bytes) and fallback:
        return fallback
    if isinstance(fallback, str) and fallback:
        return fallback.encode("utf-8")
    return None


def public_baseurl(api: ModuleApi) -> Optional[str]:
    base = getattr(api._hs.config.server, "public_baseurl", None)
    if not isinstance(base, str) or not base.strip():
        return None
    return base if base.endswith("/") else base + "/"


def now_ms(api: ModuleApi) -> int:
    return int(api._hs.get_clock().time_msec())


def click_url(base: str, token: str) -> str:
    return f"{base}{CLICK_PATH}?{urlencode({'t': token})}"


def signed_click_url(
    api: ModuleApi,
    config: "PangeaChatConfig",
    *,
    user_id: str,
    destination: Dict[str, str],
    link: str,
    origin: str,
) -> str:
    """A click link outside notice delivery (the claim mail), signed exactly as a
    notice's: it names the person, its compact ``destination`` and which link it is, and
    goes through ``/n``. ``origin`` marks it as having no notice event to record an open
    against. Raises when the link cannot be signed, so the mail stays owed rather than
    going out without its link."""
    from synapse_pangea_chat.notice_delivery.tokens import (
        MILLISECONDS_PER_DAY,
        sign_token,
    )

    secret = token_secret(api, config)
    base = public_baseurl(api)
    if secret is None or base is None:
        raise RuntimeError(
            "a click link needs the token secret and the homeserver's public_baseurl"
        )
    token = sign_token(
        secret,
        {"k": TOKEN_KIND_CLICK, "u": user_id, "d": destination, "l": link, "o": origin},
        now_ms=now_ms(api),
        ttl_ms=config.notice_token_ttl_days * MILLISECONDS_PER_DAY,
    )
    return click_url(base, token)


def unsubscribe_url(base: str, token: str) -> str:
    return f"{base}{UNSUBSCRIBE_PATH}?{urlencode({'t': token})}"


def app_url(
    app_base_url: str,
    *,
    activity_id: Optional[str],
    session_room_id: Optional[str],
) -> str:
    """The client's external URL contract: the shareable activity link
    (``/:activityId``, optional ``?roomid=``) or the World map root."""
    base = app_base_url.rstrip("/")
    if not activity_id:
        return f"{base}/"
    url = f"{base}/{quote(activity_id, safe='')}"
    if session_room_id:
        url += "?" + urlencode({"roomid": session_room_id})
    return url


def preference_rows(raw_preferences):
    """Display the opt-out categories with their effective persisted state.

    Only the global-off categories get a row under the page's master switch. The
    missed-message switch is rendered apart, outside the master, because the global
    off does not cover it. Course invitations get no switch until their send path
    reads this store, and credential mail cannot be refused."""
    from synapse_pangea_chat.notice_delivery.categories import (
        GLOBAL_OFF_CATEGORIES,
        is_refused,
        parse_preferences,
    )

    preferences = parse_preferences(raw_preferences)
    return [
        {
            "id": category,
            "label": label,
            "enabled": not is_refused(preferences, category),
        }
        for category, label in CATEGORY_LABELS.items()
        if category in GLOBAL_OFF_CATEGORIES
    ]


def workspace_path_ok(path: Any) -> bool:
    """A workspace path: one leading slash, no scheme or host, printable, bounded."""
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        return False
    if len(path) > WORKSPACE_PATH_MAX or "://" in path or "\\" in path:
        return False
    return all(32 <= ord(ch) < 127 for ch in path)


def external_host_allowed(url: Any, hosts: Iterable[str]) -> bool:
    """Whether ``url`` is an https link to one of the allowed ``hosts``."""
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and bool(host) and host in {h.lower() for h in hosts}


def token_destination(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The compact destination a click token names. Links issued before
    destinations existed carry only the activity ids, and resolve as they
    always did."""
    compact = payload.get("d")
    if isinstance(compact, dict) and compact.get("k") in DESTINATION_KINDS:
        return compact
    if isinstance(payload.get("a"), str):
        return {"k": "activity", "a": payload["a"], "s": payload.get("s")}
    return {"k": "app"}


def dashboard_url(
    admin_dash_base_url: str,
    course_room_id: Optional[str],
    server_name: Optional[str] = None,
) -> str:
    """The teacher dashboard: a course's overview, else the course list (from which a
    single-course teacher is taken into their course). The dashboard's own link form
    (admin-dash ``src/lib/route-id.ts``): a room on this homeserver (``server_name``)
    is linked by its local id alone, ``/courses/<local>/``, and the dashboard adds
    ``!`` and ``:<server name>`` back; any other room id is the full id. Either way it
    is one path segment with its dots escaped as ``%2E``: an unescaped dot makes the
    dashboard's static export reload the page.

    The short form needs a dashboard that reads it: deploy this only where that
    dashboard is already live, since an older one reads the bare local id as the id.
    """
    base = admin_dash_base_url.rstrip("/")
    if not course_room_id:
        return f"{base}/courses"
    segment = course_room_id
    if server_name and course_room_id.startswith("!"):
        local, sep, server = course_room_id[1:].partition(":")
        if local and sep and server == server_name:
            segment = local
    return f"{base}/courses/{quote(segment, safe='').replace('.', '%2E')}/"


def destination_url(
    app_base_url: str,
    destination: Dict[str, Any],
    external_link_hosts: Iterable[str],
    admin_dash_base_url: Optional[str] = None,
    server_name: Optional[str] = None,
) -> str:
    """The URL a click on a destination lands on. The workspace URL grammar is
    the client's (routing.instructions.md): ``app`` is the World map root;
    ``activity`` is the shareable activity link (``/:activityId``, with
    ``?roomid=`` when a session exists); ``?c=`` is the course context and
    ``left=course`` opens its card; ``?right=`` opens a settings page;
    ``workspace`` is the app base plus the signed path. ``dashboard`` opens the
    educator dashboard's course page (by local id alone for a course on
    ``server_name``), or its course list without a course.
    ``external`` is re-checked against the allowed hosts here, at the click.
    Anything that does not resolve lands on the World map."""
    base = app_base_url.rstrip("/")
    kind = destination.get("k")
    if kind == "dashboard" and admin_dash_base_url:
        course = destination.get("c")
        return dashboard_url(
            admin_dash_base_url,
            course if isinstance(course, str) else None,
            server_name,
        )
    if kind == "activity":
        return app_url(
            base, activity_id=destination.get("a"), session_room_id=destination.get("s")
        )
    if kind == "course" and isinstance(destination.get("c"), str):
        return f"{base}/?{urlencode({'c': destination['c'], 'left': 'course'})}"
    if kind == "subscription":
        return f"{base}/?right={SUBSCRIPTION_PANEL_TOKEN}"
    if kind == "workspace" and workspace_path_ok(destination.get("p")):
        # Any in-app destination the client's URL grammar can express, signed as the path the
        # caller built; a new in-app surface needs no change here.
        return f"{base}{destination['p']}"
    if kind == "external":
        url = destination.get("u")
        if external_host_allowed(url, external_link_hosts):
            return str(url)
        # A host removed from the allowlist retires the links already sent:
        # the person still lands somewhere safe, and the fallback is logged.
        logger.warning(
            "notice external destination host no longer allowed; redirecting home"
        )
    return f"{base}/"
