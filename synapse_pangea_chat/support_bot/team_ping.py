"""Telling the team that someone in a support chat needs a person.

The one place the ping leaves the module. The team's room is on matrix.org and
this module holds no credentials for it, so the ping has to go through a
service that already posts there. Which one is not decided
(pangeachat/.github#1197). Until it is, every ping raises, and the user is
told the truth: the team was not reached, and here is the email address.
"""

from __future__ import annotations

import attr


@attr.s(auto_attribs=True, frozen=True, slots=True)
class Escalation:
    """Everything the team is sent. Never add message text: the team's room is
    not on our server."""

    user_id: str
    reason: str
    chat_link: str


class TeamNotReached(Exception):
    """The ping was not made. ``reason`` is a fixed code for Sentry."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def ping_team(escalation: Escalation) -> None:
    """Returns once the team's room has the post; raises otherwise."""
    raise TeamNotReached("no_ping_path")
