"""Sending the claim notice, once, with a retry for a failed send.

The notice is the second email of a requested course's claim, the share kit,
sent to the claiming account's confirmed address, or, when it has none, to the
address the course was requested from or the delivery address the caller last
gave (knock-with-code.instructions.md, "Codes, share kit and existing
courses"). It is
how the teacher is sent on to the course, so a transient mail failure must not
lose it: the admin code is already spent by then, and resubmitting the link
answers "code not found".

``notify`` sends it under a lease from the claim store. ``knock_with_code``
calls it right after the claim; a looping call retries every owed notice whose
lease has run out. Each process that loads the module runs the loop, and the
lease is what keeps any one notice to one sender.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional, cast

from synapse.api.constants import EventTypes
from synapse.metrics.background_process_metrics import run_as_background_process
from synapse.module_api import ModuleApi

from synapse_pangea_chat.email_invite.claim_email_copy import (
    ClaimCopy,
    ClaimCopyUnusable,
    ClaimEmailCopy,
)
from synapse_pangea_chat.email_invite.course_claim_emails import CourseClaimMailer
from synapse_pangea_chat.email_invite.course_claims import (
    MAX_NOTICE_ATTEMPTS,
    CourseClaimStore,
)
from synapse_pangea_chat.moderation.compat import (
    background_process_args,
    looping_call_interval,
)
from synapse_pangea_chat.notice_delivery.common import (
    CLICK_ORIGIN_CLAIM_MAIL,
    signed_click_url,
)
from synapse_pangea_chat.notice_delivery.request import Destination

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

try:
    import sentry_sdk  # type: ignore[import-not-found]
# silent-ok: sentry-sdk is an optional Synapse extra; without it captures are no-ops (below)
except ImportError:
    sentry_sdk = None

logger = logging.getLogger(
    "synapse.module.synapse_pangea_chat.email_invite.course_claim_notice"
)

#: How long one send holds the notice before another may try it. Well past the
#: mailer's own bound (SEND_TIMEOUT_SECONDS), so no send is still being waited
#: on when the next may start. A send given up on can still deliver if the mail
#: server recovers, so a retry after a stall can repeat the email: accepted,
#: because the email carries nothing single use, and losing it would leave the
#: teacher without the link to share.
NOTICE_LEASE_MS = 10 * 60 * 1000
#: How often the retry looks for owed notices.
RETRY_INTERVAL_SECONDS = 5 * 60
#: The Teacher Support calendar, the module's own share kit's second link (the
#: engagement check-in's call to action).
TEACHER_SUPPORT_URL = "https://calendar.app.google/mLWQeUmdB5pdLjK66"


def _capture_exception(e: Exception) -> None:
    if sentry_sdk is not None:
        sentry_sdk.capture_exception(e)


class ClaimNoticeAbandoned(Exception):
    """A claim notice failed ``MAX_NOTICE_ATTEMPTS`` times and is no longer
    retried; the requesting teacher has not been told their course was
    claimed."""


class CourseClaimNotifier:
    def __init__(
        self,
        api: ModuleApi,
        config: "PangeaChatConfig",
        store: CourseClaimStore,
        mailer: CourseClaimMailer,
    ) -> None:
        self._api = api
        self._config = config
        self._store = store
        self._mailer = mailer
        self._copy = ClaimEmailCopy(api, config)
        self._clock = api._hs.get_clock()

    def start_retry_loop(self) -> None:
        self._clock.looping_call(
            cast(Any, run_as_background_process),
            cast(Any, looping_call_interval(RETRY_INTERVAL_SECONDS)),
            *background_process_args(
                self._api._hs,
                "pangea_course_claim_notice_retry",
                self.retry_outstanding,
            ),
        )

    async def retry_outstanding(self) -> None:
        try:
            owed = await self._store.outstanding_notices(self._clock.time_msec())
        except Exception as e:
            logger.warning(f"Failed to list owed claim notices: {type(e).__name__}")
            _capture_exception(e)
            return
        for room_id, claimer_id in owed:
            await self.notify(room_id, claimer_id)

    def notify_soon(self, room_id: str, claimer_id: str) -> None:
        """Send the claim notice in the background, as its own background process,
        so the claim request's answer never waits on it and the send (a CMS read
        and a mail server, each bounded) does not run in the request's logging
        context after the request has finished."""
        run_as_background_process(  # type: ignore[call-arg]
            *background_process_args(
                self._api._hs, "pangea_course_claim_notice", self.notify
            ),
            room_id,
            claimer_id,
        )

    async def notify(self, room_id: str, claimer_id: str) -> None:
        """Send the claim notice if it is owed and nobody else is sending it.

        Never raises: a failure is captured, and the notice stays owed for the
        retry until its attempts run out.
        """
        attempt: Optional[int] = None
        try:
            reservation = await self._store.reserve_notice(
                room_id, claimer_id, self._clock.time_msec(), NOTICE_LEASE_MS
            )
            if reservation is None:
                return
            attempt = reservation.attempt
            course_title = await self._course_title(room_id)
            cta_url, cta2_url = self._links(room_id, claimer_id)
            await self._mailer.send_course_claimed(
                email_address=await self._address(
                    claimer_id, reservation.requested_email
                ),
                course_title=course_title,
                cta_url=cta_url,
                cta2_url=cta2_url,
                copy=await self._published_copy(room_id),
            )
            await self._store.mark_notice_sent(
                room_id, claimer_id, self._clock.time_msec()
            )
        except Exception as e:
            logger.warning(
                f"Failed to send the claim notice for {room_id} "
                f"(attempt {attempt}): {type(e).__name__}"
            )
            _capture_exception(e)
            if attempt is not None and attempt >= MAX_NOTICE_ATTEMPTS:
                _capture_exception(
                    ClaimNoticeAbandoned(
                        f"Claim notice for {room_id} abandoned after {attempt} attempts"
                    )
                )

    async def _address(self, claimer_id: str, requested_email: str) -> str:
        """Where the email goes: the claiming account's own confirmed address, since
        the email's links are signed for that account and a forwarded claim link
        may have been used by someone else. An account with no confirmed address
        (some sign-ins have none), or one whose addresses cannot be read, gets it
        at the address the course was requested from, or the delivery address a
        reminder last gave, so the email always goes somewhere. Of several
        confirmed addresses, the one confirmed first."""
        try:
            threepids = await self._api._hs.get_datastores().main.user_get_threepids(
                claimer_id
            )
        except Exception as e:
            logger.warning(
                f"Could not read the claiming account's addresses: {type(e).__name__}; "
                "sending to the requesting address"
            )
            _capture_exception(e)
            return requested_email
        confirmed = sorted(
            (
                (int(getattr(t, "validated_at", 0) or 0), t.address.strip())
                for t in threepids
                if getattr(t, "medium", None) == "email"
                and isinstance(getattr(t, "address", None), str)
                and t.address.strip()
                and getattr(t, "validated_at", None)
            ),
        )
        return confirmed[0][1] if confirmed else requested_email

    async def _published_copy(self, room_id: str) -> Optional[ClaimCopy]:
        """The CMS's published copy for this email, or None for the module's own
        template. Never raises: a CMS that cannot be read, or copy that cannot be
        sent, is captured with its reason and the educator still gets the email."""
        try:
            return await self._copy.read()
        except ClaimCopyUnusable as e:
            logger.warning(
                f"Claim email copy not used for {room_id} ({e.reason}); "
                "sending the module's template"
            )
            _capture_exception(e)
        except Exception as e:
            logger.warning(
                f"Claim email copy read failed for {room_id}: {type(e).__name__}; "
                "sending the module's template"
            )
            _capture_exception(e)
        return None

    def _links(self, room_id: str, claimer_id: str) -> tuple[str, str]:
        """The email's signed links, made for the claiming account: the claimed
        course on the dashboard and the Teacher Support calendar."""
        targets: tuple[dict[str, Any], ...] = (
            {"kind": "dashboard"},
            {"kind": "external", "url": TEACHER_SUPPORT_URL},
        )
        links = []
        for target, link in zip(targets, ("cta", "cta2")):
            # Read back as stored, not parsed again: a host removed from the allowlist
            # retires the link at the click and must not keep the email from going.
            destination = Destination.stored(target).for_course(room_id)
            links.append(
                signed_click_url(
                    self._api,
                    self._config,
                    user_id=claimer_id,
                    destination=destination.compact(),
                    link=link,
                    origin=CLICK_ORIGIN_CLAIM_MAIL,
                )
            )
        return links[0], links[1]

    async def _course_title(self, room_id: str) -> str:
        state = await self._api.get_room_state(
            room_id=room_id, event_filter=[(EventTypes.Name, None)]
        )
        for event in state.values():
            if event.type == EventTypes.Name:
                return event.content.get("name") or ""
        return ""
