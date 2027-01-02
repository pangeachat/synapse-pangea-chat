"""A suspended student's plain text to a course admin or Pangea support
(pangeachat/.github#1054).

Synapse's own suspension (``suspension.py``) refuses every message a
suspended account sends. The approved design keeps one way out: the student
may still write, as plain text, into an existing one-to-one chat with an
admin of a course managing them or with Pangea support. This route is that
way and nothing more.

Contract, for the app::

    POST /_synapse/client/pangea/v1/course_management/suspended_message
    Authorization: Bearer <the student's own token>
    {"room_id": "!dm:server", "body": "plain text", "txn_id": "<client txn id>"}

    200 {"event_id": "$..."}       sent (or already sent with this txn_id)
    400 M_INVALID_PARAM            a field is missing or not as described below
    403 ORG.PANGEA.SUSPENDED_MESSAGE_NOT_ALLOWED
                                   not a chat a paused account may write in
    403 M_FORBIDDEN + the refusal  Tier 1 moderation refused the text, the
                                   same body a normal send gets
    409 ORG.PANGEA.NOT_SUSPENDED   the account is not suspended: send normally
    429 M_LIMIT_EXCEEDED           too many, from this route's limit or
                                   Synapse's own message limit
    503 ORG.PANGEA.SUSPENDED_MESSAGE_UNAVAILABLE
                                   could not check or send; try again

- ``body``: a string, 1 to ``MAX_BODY_CHARS`` characters, not only
  whitespace. It is sent exactly as given, as ``{"msgtype": "m.text",
  "body": body}``: no ``format``, no HTML, no mentions, no reply or edit
  relation, whatever else the request carries.
- ``txn_id``: a string of 1 to ``MAX_TXN_ID_CHARS`` characters, unique per
  message on the device, like the ``txnId`` of Matrix's ``PUT .../send``. A
  retry with the same one returns the first send's event, and the event
  reaches the device's sync with this ``transaction_id``, so the app's local
  echo matches it. The token must therefore belong to a device.
- The room qualifies only when, read now: the caller has joined it; it is
  not a space; anyone may join it only by invitation; it is not encrypted;
  its members (joined, invited or knocking) are exactly the caller and one
  other, except that the team account may also be in, or invited to, the chat
  with the Support account (``SupportChat``); the caller's ``m.direct``
  lists it under that other person; and that person is an admin of a
  Protected course managing the caller (not one the caller is an admin of)
  or a Pangea support account. Support is
  ``protected_courses_always_reachable`` without Pangea's bots, which are
  the AI tools the suspension pauses. Every failed check answers the same
  403, so the route reveals nothing about a room it refuses.

The event is sent as the student, through Synapse's own event creation, so
everything that checks a message still checks it: room authorisation, Tier 1
moderation (``check_event_for_spam``), Tier 2 after it is stored, Protected
course rules and the per-user message rate limit. Only the suspension check
is passed, by sending on the server's behalf (Synapse skips it for requests
the server makes). A shadow-banned account gets a made-up event ID, as
Synapse's own send route gives it.

The room's shape is checked twice: before the send, to answer plainly, and
again by ``check_event_allowed`` against the very state Synapse authorises
the event with, so a third person invited or joining in between refuses the
send, unless it is the team in the support chat. Whether the other person is
still a managing course's admin or support is not room state and is read only
before the send: a student a course stops managing in that moment writes to an admin who managed them a moment
earlier, which is accepted.

Logs carry no Matrix ID, room ID or message text.
"""

from __future__ import annotations

import logging
from typing import (
    Any,
    Awaitable,
    Callable,
    Collection,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Protocol,
    Tuple,
)

from synapse.api.constants import EventTypes, JoinRules, Membership
from synapse.api.errors import ShadowBanError, SynapseError
from synapse.http.site import SynapseRequest
from synapse.types import Requester, create_requester
from synapse.util.stringutils import random_string

from synapse_pangea_chat.bot_user_ids import is_probable_bot_user_id
from synapse_pangea_chat.student_invitations.api import (
    Result,
    StudentInvitationRoute,
    _bad,
    read_json,
    valid_room_id,
)
from synapse_pangea_chat.student_invitations.controls import Managing
from synapse_pangea_chat.student_invitations.report import report_failure

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.student_invitations.suspended_message"
)

ROUTE = "course_management_suspended_message"
MAX_BODY_CHARS = 4000
MAX_TXN_ID_CHARS = 255
SPACE_ROOM_TYPE = "m.space"
# Who may still be in the room: anyone who could read the message later.
PRESENT = (Membership.JOIN, Membership.INVITE, Membership.KNOCK)

NOT_ALLOWED = (
    403,
    {
        "error": "A paused account can only message a course admin or Pangea"
        " support, in a chat it already has with them",
        "errcode": "ORG.PANGEA.SUSPENDED_MESSAGE_NOT_ALLOWED",
    },
)
NOT_SUSPENDED = (
    409,
    {
        "error": "The account is not suspended: send the message normally",
        "errcode": "ORG.PANGEA.NOT_SUSPENDED",
    },
)
UNAVAILABLE = (
    503,
    {
        "error": "Could not send the message, try again",
        "errcode": "ORG.PANGEA.SUSPENDED_MESSAGE_UNAVAILABLE",
    },
)


class RoomFacts(NamedTuple):
    """What the route needs to know of a room, read from its current state."""

    is_space: bool
    join_rule: Optional[str]
    encrypted: bool
    # Each member who could read the room: user ID to join, invite or knock.
    present: Mapping[str, str]


# A send in flight through this route: (room, sender, device, txn_id).
FlightKey = Tuple[str, str, str, str]


class Flight:
    """What ``check_event_allowed`` checks a send in flight against, and
    whether it refused it."""

    def __init__(self, other: str) -> None:
        self.other = other
        self.refused = False


def facts_from_state(state: Mapping[Tuple[str, str], Any]) -> Optional[RoomFacts]:
    """The room's facts from its state events; None without a create event."""
    create = state.get((EventTypes.Create, ""))
    if create is None:
        return None
    rules = state.get((EventTypes.JoinRules, ""))
    present: Dict[str, str] = {}
    for (event_type, state_key), event in state.items():
        if event_type != EventTypes.Member:
            continue
        membership = event.content.get("membership")
        if membership in PRESENT:
            present[state_key] = membership
    return RoomFacts(
        is_space=create.content.get("type") == SPACE_ROOM_TYPE,
        join_rule=rules.content.get("join_rule") if rules is not None else None,
        encrypted=(EventTypes.RoomEncryption, "") in state,
        present=present,
    )


class SupportChat(NamedTuple):
    """The two accounts of a support chat the team is brought into: the one
    chat of three a suspended student may write in. Support invites the team
    there when a person is needed (support_bot), and a student who asked for
    one must not lose the chat for it."""

    support: str
    team: str


def one_to_one_with(
    facts: Optional[RoomFacts],
    caller: str,
    support_chat: Optional[SupportChat] = None,
) -> Optional[str]:
    """The other person, when the room is an invite-only, unencrypted chat
    that is not a space and whose only members are ``caller`` and them, both
    joined. In ``support_chat`` the team may be there too, or invited."""
    if facts is None or facts.is_space or facts.encrypted:
        return None
    if facts.join_rule != JoinRules.INVITE:
        return None
    present = dict(facts.present)
    if (
        support_chat is not None
        and caller != support_chat.team
        and support_chat.support in present
        and present.get(support_chat.team) in (Membership.JOIN, Membership.INVITE)
    ):
        del present[support_chat.team]
    if set(present.values()) != {Membership.JOIN} or len(present) != 2:
        return None
    others = [u for u in present if u != caller]
    return others[0] if len(others) == 1 else None


class RoomReads(Protocol):
    async def facts(self, room_id: str) -> Optional[RoomFacts]:
        """None for a room this server does not know."""
        ...

    async def direct(self, user_id: str) -> Any:
        """The user's ``m.direct`` account data, as stored."""
        ...


class Sender(Protocol):
    async def send(
        self, requester: Requester, room_id: str, body: str, txn_id: str
    ) -> str:
        """Sends ``body`` as plain text from the requester; the event ID."""
        ...


def support_accounts(always_reachable: Iterable[str]) -> FrozenSet[str]:
    """Pangea's support accounts: the always-reachable accounts that are not
    its bots."""
    return frozenset(u for u in always_reachable if not is_probable_bot_user_id(u))


def plain_text(body: str) -> Dict[str, str]:
    """The only content this route sends."""
    return {"msgtype": "m.text", "body": body}


class SynapseRoomReads:
    def __init__(self, api: Any) -> None:
        self._api = api

    async def facts(self, room_id: str) -> Optional[RoomFacts]:
        state = await self._api.get_room_state(
            room_id,
            [
                (EventTypes.Create, ""),
                (EventTypes.JoinRules, ""),
                (EventTypes.RoomEncryption, ""),
                (EventTypes.Member, None),
            ],
        )
        return facts_from_state(state)

    async def direct(self, user_id: str) -> Any:
        return await self._api.account_data_manager.get_global(user_id, "m.direct")


class SynapseSender:
    """Synapse's own event creation, on the server's behalf so the suspension
    check is passed and nothing else is: the per-user message rate limit, room
    authorisation, the spam checkers (Tier 1) and the event hooks (Tier 2,
    Protected course rules) all run. The device and ``txn_id`` give Synapse's
    own idempotency and the sync's ``transaction_id``."""

    def __init__(self, api: Any) -> None:
        self._creator = api._hs.get_event_creation_handler()
        self._server_name = api.server_name

    async def send(
        self, requester: Requester, room_id: str, body: str, txn_id: str
    ) -> str:
        as_server = create_requester(
            requester.user,
            access_token_id=requester.access_token_id,
            device_id=requester.device_id,
            shadow_banned=requester.shadow_banned,
            authenticated_entity=self._server_name,
        )
        sender = requester.user.to_string()
        event, _ = await self._creator.create_and_send_nonmember_event(
            as_server,
            {
                "type": EventTypes.Message,
                "room_id": room_id,
                "sender": sender,
                "content": plain_text(body),
            },
            ratelimit=True,
            txn_id=txn_id,
        )
        return str(event.event_id)


class SuspendedMessages:
    def __init__(
        self,
        is_suspended: Callable[[str], Awaitable[bool]],
        managing: Callable[[Collection[str]], Awaitable[Dict[str, List[Managing]]]],
        is_course_admin: Callable[[str, str], Awaitable[bool]],
        support: Collection[str],
        rooms: RoomReads,
        sender: Sender,
        support_chat: Optional[SupportChat] = None,
    ) -> None:
        self._is_suspended = is_suspended
        self._managing = managing
        self._is_course_admin = is_course_admin
        self._support = frozenset(support)
        self._rooms = rooms
        self._sender = sender
        self._support_chat = support_chat
        self._in_flight: Dict[FlightKey, Flight] = {}

    async def send(self, requester: Requester, body: Any) -> Result:
        args = body if isinstance(body, dict) else {}
        room_id = valid_room_id(args.get("room_id"))
        text = args.get("body")
        txn_id = args.get("txn_id")
        if (
            room_id is None
            or not isinstance(text, str)
            or not text.strip()
            or len(text) > MAX_BODY_CHARS
            or not isinstance(txn_id, str)
            or not 0 < len(txn_id) <= MAX_TXN_ID_CHARS
        ):
            return _bad(
                "'room_id', a non-empty string 'body' of at most"
                f" {MAX_BODY_CHARS} characters and a string 'txn_id' of at most"
                f" {MAX_TXN_ID_CHARS} characters are required"
            )
        if not requester.device_id:
            return _bad("The access token must belong to a device")
        caller = requester.user.to_string()
        key = (room_id, caller, requester.device_id, txn_id)
        if key in self._in_flight:
            # The same send is already on its way; a retry then finds it.
            return UNAVAILABLE
        try:
            if not await self._is_suspended(caller):
                return NOT_SUSPENDED
            other = await self._may_write(caller, room_id)
        except Exception as error:
            # Fails closed: a check that could not be read sends nothing.
            report_failure("suspended message check", error)
            return UNAVAILABLE
        if other is None:
            logger.info("suspended message refused: not an allowed chat")
            return NOT_ALLOWED
        flight = self._in_flight[key] = Flight(other)
        try:
            event_id = await self._sender.send(requester, room_id, text, txn_id)
        except ShadowBanError:
            # silent-ok: a shadow-banned sender is answered as Synapse's own send route answers it
            return 200, {"event_id": "$" + random_string(43)}
        except SynapseError as error:
            if flight.refused:
                # silent-ok: the room changed before the send; refused as any other room
                logger.info("suspended message refused: the chat changed")
                return NOT_ALLOWED
            # silent-ok: Synapse or moderation refused the event; the sender gets its answer
            logger.info("suspended message refused by Synapse (%s)", error.errcode)
            return error.code, error.error_dict(None)
        except Exception as error:
            report_failure("suspended message send", error)
            return UNAVAILABLE
        finally:
            del self._in_flight[key]
        logger.info("suspended message sent")
        return 200, {"event_id": event_id}

    async def _may_write(self, caller: str, room_id: str) -> Optional[str]:
        """The other person when the caller may write in the room."""
        other = one_to_one_with(
            await self._rooms.facts(room_id), caller, self._support_chat
        )
        if other is None:
            return None
        if not _lists(await self._rooms.direct(caller), other, room_id):
            return None
        return other if await self._reachable(caller, other) else None

    async def check_event_allowed(
        self, event: Any, state_events: Mapping[Tuple[str, str], Any]
    ) -> Tuple[bool, Optional[dict]]:
        """Synapse's last check of every event, with the state it is
        authorised against: a send in flight through this route is refused
        unless the room is still the chat with the same person."""
        if not self._in_flight or event.type != EventTypes.Message:
            return True, None
        metadata = event.internal_metadata
        device = getattr(metadata, "device_id", None)
        txn_id = getattr(metadata, "txn_id", None)
        if not isinstance(device, str) or not isinstance(txn_id, str):
            return True, None
        flight = self._in_flight.get((event.room_id, event.sender, device, txn_id))
        if flight is None:
            return True, None
        facts = facts_from_state(state_events)
        if one_to_one_with(facts, event.sender, self._support_chat) != flight.other:
            flight.refused = True
            return False, None
        return True, None

    async def _reachable(self, caller: str, other: str) -> bool:
        """``other`` is Pangea support or an admin of a Protected course
        managing ``caller``, other than one ``caller`` is an admin of."""
        if other in self._support:
            return True
        courses = (await self._managing([caller])).get(caller, [])
        for course in courses:
            if course.is_admin:
                continue
            if await self._is_course_admin(course.room_id, other):
                return True
        return False


def _lists(direct: Any, other: str, room_id: str) -> bool:
    if not isinstance(direct, Mapping):
        return False
    rooms = direct.get(other)
    return isinstance(rooms, (list, tuple)) and room_id in rooms


class SuspendedMessageRoute(StudentInvitationRoute):
    """The route itself: the handler needs the whole requester (its device
    and whether it is shadow-banned), not only the caller's ID."""

    async def _dispatch(self, request: SynapseRequest) -> Result:
        requester = await self._requester(request)
        if isinstance(requester, tuple):
            return requester
        return await self._handler(requester, read_json(request))
