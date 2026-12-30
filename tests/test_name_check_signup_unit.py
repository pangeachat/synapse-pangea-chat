"""Unit tests for the sign-up name checks (`name_checks.signup`)."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any, Collection, List, Optional, Tuple
from unittest.mock import patch

from synapse.module_api.callbacks.spamchecker_callbacks import RegistrationBehaviour
from synapse.types import UserID

from synapse_pangea_chat.name_checks.hook import NameChecker, NameRefusedError
from synapse_pangea_chat.name_checks.signup import (
    SignupNameChecks,
    username_as_text,
    username_refused,
)

from .test_name_check_unit import FakeModerate, _checker, _scores

SIGNUP = "synapse_pangea_chat.name_checks.signup"


class FakeApi:
    def __init__(
        self, display_name: Optional[str], *, refuse: Collection[str] = ()
    ) -> None:
        self.display_name = display_name
        self.refuse = set(refuse)
        self.set_calls: List[Tuple[str, str]] = []

    async def get_profile_for_user(self, localpart: str) -> Any:
        return SimpleNamespace(display_name=self.display_name)

    async def set_displayname(self, user_id: UserID, name: str) -> None:
        self.set_calls.append((user_id.to_string(), name))
        if name in self.refuse:
            # As the wrapped save answers a refused name.
            raise NameRefusedError()


def _moderate(checker: NameChecker) -> FakeModerate:
    moderate = checker._moderate
    assert isinstance(moderate, FakeModerate)
    return moderate


class TestUsernameAsText(unittest.TestCase):
    def test_separators_read_as_spaces(self) -> None:
        self.assertEqual(
            username_as_text("mike_hawk.99-x=y/z+w"), "mike hawk 99 x y z w"
        )

    def test_separators_only_is_empty(self) -> None:
        self.assertEqual(username_as_text("_._"), "")


class TestUsernameRefused(unittest.IsolatedAsyncioTestCase):
    async def test_refused_username(self) -> None:
        checker = _checker(_scores(sexual=0.9))
        self.assertTrue(await username_refused(checker, "ana_b"))
        self.assertEqual(_moderate(checker).calls, ["ana b"])

    async def test_names_only_check_reads_the_username_as_written(self) -> None:
        # The word lists and scores read the words apart; the names-only
        # check reads the username as typed, the form it was measured on.
        checker = _checker(_scores())
        await username_refused(checker, "ana_b")
        self.assertEqual(_moderate(checker).calls, ["ana b"])
        self.assertEqual(
            checker._judge.calls, [("ana_b", "username")]  # type: ignore[attr-defined]
        )

    async def test_clean_username(self) -> None:
        self.assertFalse(await username_refused(_checker(_scores()), "ana_b"))

    async def test_outage_allows(self) -> None:
        self.assertFalse(await username_refused(_checker(None), "ana_b"))

    async def test_failed_check_allows_and_reports(self) -> None:
        checker = _checker(_scores())
        with (
            patch.object(checker, "reported_verdict", side_effect=RuntimeError("boom")),
            patch(f"{SIGNUP}.report_failure") as report,
        ):
            self.assertFalse(await username_refused(checker, "ana_b"))
        self.assertEqual(report.call_args.args[0], "name_check_signup_username_failed")

    async def test_separators_only_skips_the_check(self) -> None:
        checker = _checker(_scores(sexual=0.9))
        self.assertFalse(await username_refused(checker, "__"))
        self.assertEqual(_moderate(checker).calls, [])


class TestRegistrationSpamCheck(unittest.IsolatedAsyncioTestCase):
    async def _behaviour(self, checker: NameChecker, username: Optional[str]) -> Any:
        checks = SignupNameChecks(FakeApi(None), checker)  # type: ignore[arg-type]
        return await checks.check_registration_for_spam(None, username, [], None)

    async def test_refused_username_is_denied(self) -> None:
        self.assertEqual(
            await self._behaviour(_checker(_scores(sexual=0.9)), "ana"),
            RegistrationBehaviour.DENY,
        )

    async def test_clean_username_is_allowed(self) -> None:
        self.assertEqual(
            await self._behaviour(_checker(_scores()), "ana"),
            RegistrationBehaviour.ALLOW,
        )

    async def test_generated_username_is_allowed(self) -> None:
        checker = _checker(_scores(sexual=0.9))
        self.assertEqual(
            await self._behaviour(checker, None), RegistrationBehaviour.ALLOW
        )
        self.assertEqual(_moderate(checker).calls, [])


class TestFirstDisplayName(unittest.IsolatedAsyncioTestCase):
    USER = "@ana_b:test"

    async def _register(
        self, checker: NameChecker, display_name: Optional[str]
    ) -> FakeApi:
        api = FakeApi(display_name)
        await SignupNameChecks(api, checker).on_user_registration(  # type: ignore[arg-type]
            self.USER
        )
        return api

    async def test_refused_name_becomes_the_username(self) -> None:
        api = await self._register(_checker(_scores(sexual=0.9)), "Google Name")
        self.assertEqual(api.set_calls, [(self.USER, "ana_b")])

    async def test_name_is_cleared_when_the_username_is_refused_too(self) -> None:
        api = FakeApi("Google Name", refuse={"ana_b"})
        checks = SignupNameChecks(api, _checker(_scores(sexual=0.9)))  # type: ignore[arg-type]
        with patch(f"{SIGNUP}.report_failure") as report:
            await checks.on_user_registration(self.USER)
        self.assertEqual(api.set_calls, [(self.USER, "ana_b"), (self.USER, "")])
        self.assertEqual(
            report.call_args.args[0], "name_check_signup_username_refused_as_name"
        )

    async def test_clean_name_stays(self) -> None:
        api = await self._register(_checker(_scores()), "Ana B")
        self.assertEqual(api.set_calls, [])

    async def test_username_as_name_is_not_checked_again(self) -> None:
        checker = _checker(_scores(sexual=0.9))
        api = await self._register(checker, "ana_b")
        self.assertEqual(api.set_calls, [])
        self.assertEqual(_moderate(checker).calls, [])

    async def test_no_name_is_not_checked(self) -> None:
        checker = _checker(_scores(sexual=0.9))
        await self._register(checker, None)
        await self._register(checker, "  ")
        self.assertEqual(_moderate(checker).calls, [])

    async def test_failure_never_fails_the_sign_up(self) -> None:
        api = FakeApi("Google Name")
        checks = SignupNameChecks(api, _checker(_scores()))  # type: ignore[arg-type]
        with (
            patch.object(api, "get_profile_for_user", side_effect=RuntimeError("boom")),
            patch(f"{SIGNUP}.report_failure") as report,
        ):
            await checks.on_user_registration(self.USER)
        self.assertEqual(
            report.call_args.args[0], "name_check_signup_display_name_failed"
        )


if __name__ == "__main__":
    unittest.main()
