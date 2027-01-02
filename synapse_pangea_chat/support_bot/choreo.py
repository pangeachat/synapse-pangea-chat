"""The support handler's answer to one message, from the choreographer.

Same exchange as chat moderation (deadline over the whole call, bounded body,
nothing of the response in an exception), on another route.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional

import attr

from synapse_pangea_chat.moderation.choreo_client import (
    KIND_SHAPE,
    ModerationCheckError,
    _exchange,
)
from synapse_pangea_chat.moderation.log_safety import _severed
from synapse_pangea_chat.support_bot.formatting import safe_html

SUPPORT_PATH = "/choreo/support"

#: Longer than the handler's own worst case, about 79: a picture described and the
#: model asked, each up to twice, then the team told and the report saved. Giving up first would lose an answer
#: that was on its way. Nobody's send waits on it.
REQUEST_TIMEOUT_SECONDS = 90.0


@attr.s(auto_attribs=True, frozen=True, slots=True)
class SupportAnswer:
    #: None when there is nothing to say: only for a ``quiet`` or ``over_limit``
    #: request.
    reply: Optional[str]
    escalate: bool
    #: Whether the handler told the team. Set when ``escalate`` is, and
    #: ``reply`` already says it.
    team_reached: Optional[bool] = None
    screen: Optional[str] = None
    destination_path: Optional[str] = None
    #: In place of ``destination_path``: a page of the teacher dashboard.
    dashboard_path: Optional[str] = None
    #: What the picture sent with the request shows, to be stored in the chat.
    image_description: Optional[str] = None
    #: ``reply`` with formatting, already cut down to what may be posted.
    reply_html: Optional[str] = None
    #: Over the daily limit: that the bot has stopped answering, in the user's
    #: language.
    limit_note: Optional[str] = None
    #: On the last message read that day: that the team was asked and the bot has
    #: stopped reading, in the user's language.
    stop_note: Optional[str] = None
    #: The step that ``reply`` suggests to the user.
    suggested_step: Optional[str] = None
    #: ``reply`` states facts from the user's account.
    account_answer: bool = False
    #: ``reply`` thanks the user for feedback.
    thanked: bool = False
    #: ``reply`` answers a request for a person.
    asked_for_person: bool = False


async def ask_support(
    payload: Mapping[str, Any],
    base_url: str,
    access_token: str,
    *,
    agent: Any,
    clock: Any,
    timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
) -> SupportAnswer:
    """No ``reply`` when the request is ``quiet``. Raises
    ModerationCheckError on any transport, HTTP, decode or shape failure: there
    is no answer then, and the caller must not invent one."""
    try:
        result = await _exchange(
            dict(payload),
            base_url,
            access_token,
            agent,
            clock,
            timeout_seconds,
            batched=False,
            path=SUPPORT_PATH,
        )
        return _validated(
            result,
            quiet=payload.get("quiet") is True,
            over_limit=payload.get("over_limit") is True,
            last_read=payload.get("last_read") is True,
        )
    except ModerationCheckError as error:
        _severed(error)
        raise


def _validated(
    result: Any,
    *,
    quiet: bool = False,
    over_limit: bool = False,
    last_read: bool = False,
) -> SupportAnswer:
    if not isinstance(result, dict):
        raise ModerationCheckError("support returned a non-object", KIND_SHAPE)
    description = _text(result, "image_description")
    if quiet:
        # Asked only to save a report: there is no reply to check.
        return SupportAnswer(None, False, image_description=description)
    escalate = result.get("escalate")
    if not isinstance(escalate, bool):
        raise ModerationCheckError("support did not say if it escalates", KIND_SHAPE)
    reply = _text(result, "reply")
    # A user whose message went to the team is always told: here, or for the last
    # message read by the note that the bot has stopped.
    if reply is None and (not over_limit or (escalate and not last_read)):
        raise ModerationCheckError("support returned no reply", KIND_SHAPE)
    reached = result.get("team_reached")
    if not isinstance(reached, bool) if escalate else reached is not None:
        raise ModerationCheckError("support returned a bad team_reached", KIND_SHAPE)
    screen = _text(result, "screen")
    path = _path(result, "destination_path")
    dashboard = _path(result, "dashboard_path")
    places = [place for place in (path, dashboard) if place is not None]
    if len(places) != (screen is not None):
        raise ModerationCheckError("support returned half a button", KIND_SHAPE)
    html = _text(result, "reply_html")
    return SupportAnswer(
        reply=reply,
        escalate=escalate,
        team_reached=reached,
        screen=screen,
        destination_path=path,
        dashboard_path=dashboard,
        image_description=description,
        reply_html=safe_html(html) if html is not None else None,
        limit_note=_text(result, "limit_note") if over_limit else None,
        stop_note=_text(result, "stop_note") if last_read else None,
        suggested_step=_step(result.get("suggested_step")),
        account_answer=result.get("account_answer") is True,
        thanked=result.get("thanked") is True,
        asked_for_person=result.get("asked_for_person") is True,
    )


def _path(result: Dict[str, Any], key: str) -> Optional[str]:
    """A path without a host: "//host" is another site to a browser."""
    path = _text(result, key)
    if path is not None and not re.fullmatch(r"/([^/\\\s]\S*)?", path):
        raise ModerationCheckError(f"support returned a bad {key}", KIND_SHAPE)
    return path


def _step(name: Any) -> Optional[str]:
    """The step's name, which is kept in the chat. Anything else costs the user
    no answer."""
    known = isinstance(name, str) and re.fullmatch(r"[a-z0-9_]{1,60}", name)
    return name if known else None


def _text(result: Dict[str, Any], key: str) -> Optional[str]:
    """An optional string; empty is the same as absent."""
    value = result.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ModerationCheckError(f"support returned a bad {key}", KIND_SHAPE)
    return value.strip() or None
