"""Name checks at sign-up, through Synapse's public module callbacks.

- `check_registration_for_spam` runs in `RegistrationHandler.register_user`
  on every route that creates an account, before the account exists, so a
  refused username is never created. Synapse answers that refusal with its
  own vague 429; the module's sign-up endpoint checks the username first and
  says why (`register_email`).
- `on_user_registration` runs right after the account is stored. A first
  display name other than the username (an SSO sign-up's name, an admin's or
  the module's) skipped the display-name hook, so it is checked here and,
  when refused, replaced with the username.

Both fail open: an error here must never stop a sign-up, so each reports to
Sentry and lets the account through. Neither logs the name or the account.
"""

from __future__ import annotations

import re
from typing import Collection, Optional, Tuple

from synapse.module_api import ModuleApi
from synapse.module_api.callbacks.spamchecker_callbacks import RegistrationBehaviour
from synapse.types import UserID

from synapse_pangea_chat.moderation.compat import reraise_if_cancelled
from synapse_pangea_chat.moderation.log_safety import report_failure
from synapse_pangea_chat.name_checks.hook import (
    DISPLAY_NAME,
    USERNAME,
    NameChecker,
    NameRefusedError,
)

#: The separators a localpart may use between words, read as spaces so the
#: word lists see "mike_hawk" as two words.
_LOCALPART_SEPARATORS = re.compile(r"[._=/+\-]+")


def username_as_text(localpart: str) -> str:
    """A localpart as the words it spells, for the word lists and scores."""
    return _LOCALPART_SEPARATORS.sub(" ", localpart).strip()


async def username_refused(checker: NameChecker, localpart: str) -> bool:
    """Whether the check refuses this username. A check that fails lets the
    username through and reports it: a failure must not stop a sign-up."""
    text = username_as_text(localpart)
    if not text:
        return False
    try:
        verdict = await checker.reported_verdict(
            text, kind=USERNAME, as_written=localpart
        )
    # silent-ok: a failed check must not stop a sign-up; reported to Sentry
    except Exception as exc:
        reraise_if_cancelled(exc)
        report_failure(
            "name_check_signup_username_failed",
            "Name check: the sign-up username check failed; username allowed",
            exc,
        )
        return False
    return verdict.refused


class SignupNameChecks:
    def __init__(self, api: ModuleApi, checker: NameChecker) -> None:
        self._api = api
        self._checker = checker

    def register(self) -> None:
        self._api.register_spam_checker_callbacks(
            check_registration_for_spam=self.check_registration_for_spam
        )
        self._api.register_account_validity_callbacks(
            on_user_registration=self.on_user_registration
        )

    async def check_registration_for_spam(
        self,
        email_threepid: Optional[dict],
        username: Optional[str],
        request_info: Collection[Tuple[str, str]],
        auth_provider_id: Optional[str] = None,
    ) -> RegistrationBehaviour:
        if not username:
            # Synapse generates the localpart (guests, some SSO flows).
            return RegistrationBehaviour.ALLOW
        if await username_refused(self._checker, username):
            return RegistrationBehaviour.DENY
        return RegistrationBehaviour.ALLOW

    async def on_user_registration(self, user: str) -> None:
        try:
            await self._replace_refused_first_name(UserID.from_string(user))
        # silent-ok: the account already exists; a failure here must not fail the sign-up, reported to Sentry
        except Exception as exc:
            reraise_if_cancelled(exc)
            report_failure(
                "name_check_signup_display_name_failed",
                "Name check: the sign-up display name check failed; the name "
                "stays unchecked",
                exc,
            )

    async def _replace_refused_first_name(self, user_id: UserID) -> None:
        profile = await self._api.get_profile_for_user(user_id.localpart)
        name = profile.display_name
        if not name or not name.strip() or name == user_id.localpart:
            # No name, or the username, which the spam check already judged.
            return
        verdict = await self._checker.reported_verdict(name.strip(), kind=DISPLAY_NAME)
        if not verdict.refused:
            return
        try:
            # Through the wrapped save, which checks the username as a name.
            await self._api.set_displayname(user_id, user_id.localpart)
        # silent-ok: the refusal is acted on (the name is cleared) and reported to Sentry
        except NameRefusedError:
            # The username passed the sign-up check but not as a name (it
            # was checked with its separators as spaces, or moderation was
            # down then). Clear the name rather than keep the refused one;
            # an empty name is not checked.
            report_failure(
                "name_check_signup_username_refused_as_name",
                "Name check: a sign-up name and the username that replaced it "
                "were both refused; the name was cleared",
                level="warning",
            )
            await self._api.set_displayname(user_id, "")
