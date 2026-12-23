"""Announcements a course admin writes now and the server posts at the time they
chose, to the course's Announcements chat, from them (admin-dash#597).

``store`` keeps one row for each, ``api`` is the routes, ``sender`` posts them.
"""

from typing import Any, Callable, Sequence, Tuple, cast

from synapse.api.constants import EventTypes
from synapse.http.site import SynapseRequest
from synapse.module_api import ModuleApi
from twisted.web.resource import Resource

from synapse_pangea_chat.activity_session_previews.get_activity_session_previews import (
    has_valid_via,
)
from synapse_pangea_chat.announcements_entry import is_announcements_alias
from synapse_pangea_chat.notice_delivery.rate_limit import SlidingWindowRateLimiter
from synapse_pangea_chat.scheduled_announcements.api import (
    ScheduledAnnouncementHandlers,
)
from synapse_pangea_chat.scheduled_announcements.sender import AnnouncementSender
from synapse_pangea_chat.scheduled_announcements.store import (
    ScheduledAnnouncementStore,
)
from synapse_pangea_chat.student_invitations.api import PREFIX, StudentInvitationRoute
from synapse_pangea_chat.student_invitations.rate_limits import limit_for
from synapse_pangea_chat.student_invitations.rooms import (
    ModuleCourseAdmins,
    ModuleCourseRooms,
)

__all__ = ["register_scheduled_announcements"]

PATH = PREFIX + "scheduled_announcements"


class ModuleAnnouncementsChats:
    def __init__(self, api: Any) -> None:
        self._api = api
        self._main = api._hs.get_datastores().main

    async def is_announcements_chat(self, course: str, chat: str) -> bool:
        """Whether the course links the chat and it carries the app's
        Announcements mark. Read fresh on every call."""
        link = (EventTypes.SpaceChild, chat)
        state = await self._api.get_room_state(room_id=course, event_filter=[link])
        if link not in state or not has_valid_via(state[link].content):
            return False
        # cast: mypy reads Synapse's @cached descriptor as the unbound function.
        aliases: Sequence[str] = await cast(Any, self._main).get_aliases_for_room(chat)
        return any(is_announcements_alias(alias) for alias in aliases)


class _ListAndAdd(Resource):
    """The path itself: GET lists and POST adds. Not a leaf, because the other
    routes are its children."""

    def __init__(self, listing: Resource, adding: Resource) -> None:
        super().__init__()
        self._listing = listing
        self._adding = adding

    def render_GET(self, request: SynapseRequest) -> Any:
        return self._listing.render(request)

    def render_POST(self, request: SynapseRequest) -> Any:
        return self._adding.render(request)


def register_scheduled_announcements(
    api: ModuleApi, config: Any
) -> ScheduledAnnouncementStore:
    store = ScheduledAnnouncementStore(api._hs)
    admins = ModuleCourseAdmins(api)
    chats = ModuleAnnouncementsChats(api)
    sender = AnnouncementSender(api, store, admins, chats)
    handlers = ScheduledAnnouncementHandlers(
        store, admins, ModuleCourseRooms(api), chats, sender
    )

    def limiter(name: str) -> SlidingWindowRateLimiter:
        burst, seconds = limit_for(config.student_invitation_rate_limits, name)
        return SlidingWindowRateLimiter(
            requests_per_burst=burst, burst_duration_seconds=seconds
        )

    # One allowance for reading and one that every write shares.
    limiters = {
        "GET": limiter("scheduled_announcements_read"),
        "POST": limiter("scheduled_announcements_write"),
    }

    def route(what: str, method: str, handler: Callable[..., Any]) -> Resource:
        return StudentInvitationRoute(
            api._hs,
            f"scheduled announcements {what}",
            method,
            "teacher",
            handler,
            limiters[method],
        )

    api.register_web_resource(
        path=PATH,
        resource=_ListAndAdd(
            route("list", "GET", handlers.list), route("add", "POST", handlers.add)
        ),
    )
    writes: Tuple[Tuple[str, Callable[..., Any]], ...] = (
        ("change", handlers.change),
        ("send", handlers.send),
        ("delete", handlers.delete),
    )
    for what, handler in writes:
        api.register_web_resource(
            path=f"{PATH}/{what}", resource=route(what, "POST", handler)
        )

    async def account_changed(user_id: str, deactivated: bool, by_admin: bool) -> None:
        # Synapse's own hook, so every way an account is deleted is covered.
        if deactivated:
            await store.strip_writer(user_id)

    api.register_third_party_rules_callbacks(
        on_user_deactivation_status_changed=account_changed
    )
    sender.start()
    return store
