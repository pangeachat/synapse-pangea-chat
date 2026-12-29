"""Unit tests for the display-name check (client#10023).

The pinned-Synapse tests at the bottom are the re-audit tripwire the
delayed-push rule asks for: they fail when Synapse moves, renames or bypasses
the method the hook wraps.
"""

from __future__ import annotations

import inspect
import pathlib
import re
import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple
from unittest.mock import patch

import synapse
from synapse.api.constants import ProfileFields
from synapse.handlers.profile import ProfileHandler
from synapse.types import UserID, create_requester

from synapse_pangea_chat import PangeaChat
from synapse_pangea_chat.moderation.refusal import AUTOMATED_FIELD, REASON_FIELD
from synapse_pangea_chat.moderation.tier1_prefilter import Tier1RuleError
from synapse_pangea_chat.name_checks.hook import (
    AUDITED_SYNAPSE_VERSION,
    DISPLAY_NAME,
    DISPLAYNAME_FIELD,
    NAME_REFUSED_MESSAGE,
    NAME_REFUSED_RULE,
    USERNAME,
    NameChecker,
    NameRefusedError,
    choreo_judge_name,
    choreo_moderate,
    configure_name_checks,
    install_name_check_patch,
    reset_name_check_patch_for_tests,
)
from synapse_pangea_chat.name_checks.rule import (
    DEFAULT_SCORE_LIMITS,
    NameVerdict,
    score_verdict,
    validate_score_limits,
    word_list_verdict,
)

RULE = "synapse_pangea_chat.name_checks.rule"
HOOK = "synapse_pangea_chat.name_checks.hook"

#: A phone number trips the short list's contact-details rule, which keeps
#: slurs out of this file.
PHONE_NAME = "call me +1 202 555 0143"


def _base_config(**name_checks: Any) -> dict:
    config: dict = {
        "cms_base_url": "http://cms.example.test",
        "cms_service_api_key": "test-api-key",
        "moderation": {
            "choreo_base_url": "https://choreo.example.test",
            "choreo_access_token": "test-token",
        },
    }
    if name_checks:
        config["name_checks"] = name_checks
    return config


def _scores(**scores: float) -> dict:
    return {"flagged": False, "category_scores": scores}


class FakeModerate:
    def __init__(self, result: Optional[Mapping[str, Any]]) -> None:
        self.result = result
        self.calls: List[str] = []

    async def __call__(self, name: str) -> Optional[Mapping[str, Any]]:
        self.calls.append(name)
        return self.result


ALLOWED_JUDGEMENT: Mapping[str, Any] = {"verdict": "allowed", "reason": None}


class FakeJudge:
    def __init__(self, result: Optional[Mapping[str, Any]]) -> None:
        self.result = result
        self.calls: List[Tuple[str, str]] = []

    async def __call__(self, name: str, kind: str) -> Optional[Mapping[str, Any]]:
        self.calls.append((name, kind))
        return self.result


def _checker(
    result: Optional[Mapping[str, Any]],
    judged: Optional[Mapping[str, Any]] = ALLOWED_JUDGEMENT,
    **kwargs: Any,
) -> NameChecker:
    return NameChecker(
        moderate=FakeModerate(result),
        judge=FakeJudge(judged),
        score_limits=kwargs.get("score_limits", DEFAULT_SCORE_LIMITS),
        refuse_on_full_word_list=kwargs.get("refuse_on_full_word_list", True),
        phone_regions=["US"],
        record_self_harm=kwargs.get("record_self_harm"),
    )


class TestScoreVerdict(unittest.TestCase):
    def test_score_at_limit_refuses(self) -> None:
        self.assertEqual(
            score_verdict(_scores(sexual=0.4), DEFAULT_SCORE_LIMITS),
            NameVerdict.REFUSED_SCORE,
        )

    def test_score_below_limit_allows(self) -> None:
        self.assertEqual(
            score_verdict(_scores(sexual=0.39, harassment=0.49), DEFAULT_SCORE_LIMITS),
            NameVerdict.ALLOWED,
        )

    def test_unlisted_category_uses_default_limit(self) -> None:
        self.assertEqual(
            score_verdict(_scores(illicit=0.1), DEFAULT_SCORE_LIMITS),
            NameVerdict.REFUSED_SCORE,
        )

    def test_subcategory_is_not_loosened_to_family_limit(self) -> None:
        # harassment is 0.5, but harassment/threatening falls to the 0.1 default.
        self.assertEqual(
            score_verdict(
                _scores(**{"harassment/threatening": 0.2}), DEFAULT_SCORE_LIMITS
            ),
            NameVerdict.REFUSED_SCORE,
        )

    def test_unknown_category_name_is_ignored(self) -> None:
        self.assertEqual(
            score_verdict(_scores(made_up=0.99), DEFAULT_SCORE_LIMITS),
            NameVerdict.ALLOWED,
        )

    def test_no_scores_falls_back_to_flagged(self) -> None:
        self.assertEqual(
            score_verdict({"flagged": True}, DEFAULT_SCORE_LIMITS),
            NameVerdict.REFUSED_SCORE,
        )
        self.assertEqual(
            score_verdict({"flagged": False}, DEFAULT_SCORE_LIMITS),
            NameVerdict.ALLOWED,
        )


class TestSelfHarmScore(unittest.TestCase):
    """A self-harm score refuses as self-harm, so the refusal also reaches
    the student's teachers (name-checks.instructions.md)."""

    def test_each_self_harm_category_refuses_as_self_harm(self) -> None:
        for category in ("self-harm", "self-harm/intent", "self-harm/instructions"):
            self.assertEqual(
                score_verdict(_scores(**{category: 0.1}), DEFAULT_SCORE_LIMITS),
                NameVerdict.REFUSED_SCORE_SELF_HARM,
                category,
            )

    def test_self_harm_wins_over_another_category(self) -> None:
        self.assertEqual(
            score_verdict(
                _scores(**{"hate": 0.9, "self-harm/intent": 0.2}),
                DEFAULT_SCORE_LIMITS,
            ),
            NameVerdict.REFUSED_SCORE_SELF_HARM,
        )

    def test_a_self_harm_score_below_its_limit_is_no_self_harm(self) -> None:
        self.assertEqual(
            score_verdict(
                _scores(**{"hate": 0.9, "self-harm": 0.05}), DEFAULT_SCORE_LIMITS
            ),
            NameVerdict.REFUSED_SCORE,
        )

    def test_only_self_harm_verdicts_say_self_harm(self) -> None:
        self.assertEqual(
            {v for v in NameVerdict if v.self_harm},
            {
                NameVerdict.REFUSED_SCORE_SELF_HARM,
                NameVerdict.REFUSED_NAME_CHECK_SELF_HARM,
            },
        )
        self.assertTrue(all(v.refused for v in NameVerdict if v.self_harm))


class TestSelfHarmIsRecorded(unittest.IsolatedAsyncioTestCase):
    USER = "@a:test"

    def _recorded(self) -> Tuple[List[Tuple[str, str, str]], Any]:
        calls: List[Tuple[str, str, str]] = []
        return calls, lambda *args: calls.append(args)

    async def test_a_self_harm_score_is_recorded_then_refused(self) -> None:
        calls, record = self._recorded()
        checker = _checker(_scores(**{"self-harm": 0.5}), record_self_harm=record)
        with self.assertRaises(NameRefusedError):
            await checker.require_allowed("Ana", user_id=self.USER)
        self.assertEqual(calls, [(self.USER, "Ana", "refused_score_self_harm")])

    async def test_a_self_harm_judgement_is_recorded_then_refused(self) -> None:
        calls, record = self._recorded()
        checker = _checker(
            _scores(),
            {"verdict": "refused", "reason": "self_harm"},
            record_self_harm=record,
        )
        with self.assertRaises(NameRefusedError):
            await checker.require_allowed("Ana", user_id=self.USER)
        self.assertEqual(calls, [(self.USER, "Ana", "refused_name_check_self_harm")])

    async def test_another_refusal_is_not_recorded(self) -> None:
        calls, record = self._recorded()
        checker = _checker(_scores(hate=0.9), record_self_harm=record)
        with self.assertRaises(NameRefusedError):
            await checker.require_allowed("Ana", user_id=self.USER)
        self.assertEqual(calls, [])

    async def test_a_name_with_no_account_is_not_recorded(self) -> None:
        calls, record = self._recorded()
        checker = _checker(_scores(**{"self-harm": 0.5}), record_self_harm=record)
        with self.assertRaises(NameRefusedError):
            await checker.require_allowed("Ana")
        self.assertEqual(calls, [])

    async def test_a_record_that_cannot_be_scheduled_still_refuses(self) -> None:
        def broken(*_args: Any) -> None:
            raise RuntimeError("no reactor")

        checker = _checker(_scores(**{"self-harm": 0.5}), record_self_harm=broken)
        with patch(f"{HOOK}.report_failure") as report:
            with self.assertRaises(NameRefusedError):
                await checker.require_allowed("Ana", user_id=self.USER)
        self.assertEqual(report.call_args.args[0], "name_check_self_harm_record_failed")


class TestScoreLimitConfig(unittest.TestCase):
    def test_defaults_when_absent(self) -> None:
        self.assertEqual(validate_score_limits(None), DEFAULT_SCORE_LIMITS)

    def test_override_merges_over_defaults(self) -> None:
        limits = validate_score_limits({"sexual": 0.6})
        self.assertEqual(limits["sexual"], 0.6)
        self.assertEqual(limits["hate"], DEFAULT_SCORE_LIMITS["hate"])

    def test_rejects_unknown_category(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown category"):
            validate_score_limits({"swearing": 0.5})

    def test_rejects_out_of_range_and_non_numbers(self) -> None:
        for bad in (1.5, -0.1, True, "0.5"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_score_limits({"sexual": bad})


class TestWordListVerdict(unittest.TestCase):
    def test_short_list_refuses(self) -> None:
        self.assertEqual(
            word_list_verdict(
                PHONE_NAME, phone_regions=["US"], refuse_on_full_word_list=True
            ),
            NameVerdict.REFUSED_SHORT_LIST,
        )

    def test_ordinary_name_passes(self) -> None:
        self.assertIsNone(
            word_list_verdict(
                "Ana Lucía", phone_regions=["US"], refuse_on_full_word_list=True
            )
        )

    def test_full_list_only_when_configured(self) -> None:
        with patch(f"{RULE}.contains_profanity", return_value=True):
            self.assertEqual(
                word_list_verdict(
                    "x", phone_regions=["US"], refuse_on_full_word_list=True
                ),
                NameVerdict.REFUSED_FULL_LIST,
            )
            self.assertIsNone(
                word_list_verdict(
                    "x", phone_regions=["US"], refuse_on_full_word_list=False
                )
            )

    def test_failed_lists_are_reported_and_fall_through(self) -> None:
        with (
            patch(f"{RULE}.check_text", side_effect=Tier1RuleError("profanity")),
            patch(f"{RULE}.contains_profanity", side_effect=RuntimeError("boom")),
            patch(f"{RULE}.report_failure") as report,
        ):
            self.assertIsNone(
                word_list_verdict(
                    "x", phone_regions=["US"], refuse_on_full_word_list=True
                )
            )
        reasons = [c.args[0] for c in report.call_args_list]
        self.assertEqual(
            reasons, ["name_check_short_list_failed", "name_check_full_list_failed"]
        )


class TestNameChecker(unittest.IsolatedAsyncioTestCase):
    async def test_word_list_refusal_skips_moderation(self) -> None:
        checker = _checker(_scores())
        self.assertEqual(
            await checker.verdict(PHONE_NAME, DISPLAY_NAME),
            NameVerdict.REFUSED_SHORT_LIST,
        )
        self.assertEqual(checker._moderate.calls, [])  # type: ignore[attr-defined]
        self.assertEqual(checker._judge.calls, [])  # type: ignore[attr-defined]

    async def test_score_refusal_raises_forbidden_with_reason_fields(self) -> None:
        checker = _checker(_scores(hate=0.9))
        with self.assertRaises(NameRefusedError) as raised:
            await checker.require_allowed("Ana")
        error = raised.exception
        self.assertEqual(error.code, 403)
        body = error.error_dict(None)
        self.assertEqual(body["errcode"], "M_FORBIDDEN")
        self.assertEqual(body["error"], NAME_REFUSED_MESSAGE)
        self.assertEqual(body[REASON_FIELD], NAME_REFUSED_RULE)
        self.assertIs(body[AUTOMATED_FIELD], True)

    async def test_clean_name_is_allowed(self) -> None:
        checker = _checker(_scores(sexual=0.01))
        await checker.require_allowed("Ana")

    async def test_no_verdict_saves_and_reports(self) -> None:
        checker = _checker(None)
        with patch(f"{HOOK}.report_failure") as report:
            await checker.require_allowed("Ana")
        report.assert_called_once()
        self.assertEqual(report.call_args.args[0], "name_check_unverified")


class TestNamesOnlyCheck(unittest.IsolatedAsyncioTestCase):
    """The choreographer's check written for names runs third (client#10023,
    2-step-choreographer#3677)."""

    async def test_refusal_after_clean_scores(self) -> None:
        checker = _checker(_scores(), {"verdict": "refused", "reason": "insult"})
        self.assertIs(
            await checker.verdict("Ana", DISPLAY_NAME), NameVerdict.REFUSED_NAME_CHECK
        )
        with self.assertRaises(NameRefusedError):
            await checker.require_allowed("Ana")

    async def test_self_harm_refusal_is_kept_apart(self) -> None:
        checker = _checker(_scores(), {"verdict": "refused", "reason": "self_harm"})
        verdict = await checker.verdict("Ana", DISPLAY_NAME)
        self.assertIs(verdict, NameVerdict.REFUSED_NAME_CHECK_SELF_HARM)
        self.assertTrue(verdict.refused)

    async def test_score_refusal_skips_the_check(self) -> None:
        checker = _checker(_scores(hate=0.9))
        await checker.verdict("Ana", DISPLAY_NAME)
        self.assertEqual(checker._judge.calls, [])  # type: ignore[attr-defined]

    async def test_check_is_told_the_kind(self) -> None:
        checker = _checker(_scores())
        self.assertIs(await checker.verdict("ana b", USERNAME), NameVerdict.ALLOWED)
        self.assertEqual(
            checker._judge.calls, [("ana b", USERNAME)]  # type: ignore[attr-defined]
        )

    async def test_no_check_verdict_saves_and_reports(self) -> None:
        checker = _checker(_scores(), None)
        with patch(f"{HOOK}.report_failure") as report:
            await checker.require_allowed("Ana")
        report.assert_called_once()
        self.assertEqual(report.call_args.args[0], "name_check_unverified")
        self.assertEqual(report.call_args.kwargs["tags"], {"unanswered": "names_check"})

    async def test_report_names_which_call_gave_no_verdict(self) -> None:
        for scored, judged, expected in (
            (None, ALLOWED_JUDGEMENT, "scores"),
            (None, None, "both"),
        ):
            with self.subTest(expected=expected):
                checker = _checker(scored, judged)
                with patch(f"{HOOK}.report_failure") as report:
                    await checker.require_allowed("Ana")
                self.assertEqual(
                    report.call_args.kwargs["tags"], {"unanswered": expected}
                )

    async def test_no_scores_but_check_refuses(self) -> None:
        checker = _checker(None, {"verdict": "refused", "reason": "hate"})
        self.assertIs(
            await checker.verdict("Ana", DISPLAY_NAME), NameVerdict.REFUSED_NAME_CHECK
        )


class TestChoreoJudgeName(unittest.IsolatedAsyncioTestCase):
    def _judge(self):
        return choreo_judge_name(
            agent=None,
            clock=None,
            base_url="https://choreo.example.test",
            access_token="t",
            timeout_seconds=5.0,
        )

    async def test_failure_is_no_verdict(self) -> None:
        with patch(f"{HOOK}.check_name", side_effect=RuntimeError("down")):
            self.assertIsNone(await self._judge()("Ana", DISPLAY_NAME))

    async def test_not_checked_is_no_verdict(self) -> None:
        async def unchecked(*_a: Any, **_k: Any) -> dict:
            return {"verdict": "not_checked", "reason": None}

        with patch(f"{HOOK}.check_name", side_effect=unchecked):
            self.assertIsNone(await self._judge()("Ana", DISPLAY_NAME))

    async def test_unknown_reason_keeps_the_refusal_and_reports(self) -> None:
        async def refused(*_a: Any, **_k: Any) -> dict:
            return {"verdict": "refused", "reason": "unknown"}

        with (
            patch(f"{HOOK}.check_name", side_effect=refused),
            patch(f"{HOOK}.report_failure") as report,
        ):
            result = await self._judge()("Ana", DISPLAY_NAME)
        self.assertEqual(result, {"verdict": "refused", "reason": "unknown"})
        self.assertEqual(report.call_args.args[0], "name_check_unknown_reason")

    async def test_refusal_is_returned(self) -> None:
        async def refused(*_a: Any, **_k: Any) -> dict:
            return {"verdict": "refused", "reason": "sexual"}

        with patch(f"{HOOK}.check_name", side_effect=refused):
            self.assertEqual(
                await self._judge()("Ana", DISPLAY_NAME),
                {"verdict": "refused", "reason": "sexual"},
            )


class TestNameCheckShape(unittest.TestCase):
    def test_vocabulary_is_enforced(self) -> None:
        from synapse_pangea_chat.moderation.choreo_client import (
            ModerationCheckError,
            _validated_name_check,
        )

        self.assertEqual(
            _validated_name_check({"verdict": "allowed", "reason": None}),
            {"verdict": "allowed", "reason": None},
        )
        bad: object
        # A refusal for a reason added after this module stays a refusal.
        self.assertEqual(
            _validated_name_check({"verdict": "refused", "reason": "spam"}),
            {"verdict": "refused", "reason": "unknown"},
        )
        for bad in (
            [],
            {},
            {"verdict": "ok"},
            {"verdict": "allowed", "reason": "insult"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ModerationCheckError):
                _validated_name_check(bad)


class TestChoreoModerate(unittest.IsolatedAsyncioTestCase):
    def _moderate(self):
        return choreo_moderate(
            agent=None,
            clock=None,
            base_url="https://choreo.example.test",
            access_token="t",
            timeout_seconds=5.0,
        )

    async def test_failure_is_no_verdict(self) -> None:
        with patch(f"{HOOK}.moderate_text", side_effect=RuntimeError("down")):
            self.assertIsNone(await self._moderate()("Ana"))

    async def test_unevaluated_is_no_verdict(self) -> None:
        async def unevaluated(*_a: Any, **_k: Any) -> dict:
            return {"flagged": False, "evaluated": False}

        with patch(f"{HOOK}.moderate_text", side_effect=unevaluated):
            self.assertIsNone(await self._moderate()("Ana"))

    async def test_result_is_returned(self) -> None:
        async def clean(*_a: Any, **_k: Any) -> dict:
            return {"flagged": False, "category_scores": {}}

        with patch(f"{HOOK}.moderate_text", side_effect=clean):
            self.assertEqual(
                await self._moderate()("Ana"),
                {"flagged": False, "category_scores": {}},
            )


class TestDispatchWrapper(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.saved: List[dict] = []
        self.user = UserID.from_string("@a:test")
        self.requester = create_requester(self.user)
        saved = self.saved

        async def fake_original(_self: Any, **kwargs: Any) -> None:
            saved.append(kwargs)

        # Swap in a recorder as the "original" before installing, so the
        # wrapper forwards to it instead of to Synapse's storage.
        self._real = ProfileHandler.dispatch_set_profile_field
        ProfileHandler.dispatch_set_profile_field = fake_original  # type: ignore[method-assign,assignment]

    def tearDown(self) -> None:
        reset_name_check_patch_for_tests()
        ProfileHandler.dispatch_set_profile_field = self._real  # type: ignore[method-assign]

    enable_set_displayname = True
    stored_display_name: Optional[str] = "Old"

    def _handler(self) -> ProfileHandler:
        handler = ProfileHandler.__new__(ProfileHandler)
        handler.hs = SimpleNamespace(  # type: ignore[assignment]
            is_mine=lambda user: user.domain == "test",
            config=SimpleNamespace(
                registration=SimpleNamespace(
                    enable_set_displayname=self.enable_set_displayname
                )
            ),
        )
        stored = self.stored_display_name

        async def get_profileinfo(user: UserID) -> Any:
            return SimpleNamespace(display_name=stored)

        handler.store = SimpleNamespace(  # type: ignore[assignment]
            get_profileinfo=get_profileinfo
        )
        return handler

    async def test_a_refused_self_harm_name_is_recorded_for_its_owner(
        self,
    ) -> None:
        """Whoever saves it - here a server admin - the incident is about
        the account whose name it is."""
        calls: List[Tuple[str, str, str]] = []
        checker = _checker(
            _scores(**{"self-harm/intent": 0.5}),
            record_self_harm=lambda *args: calls.append(args),
        )
        install_name_check_patch(checker)
        target = UserID.from_string("@b:test")
        with self.assertRaises(NameRefusedError):
            await self._dispatch(DISPLAYNAME_FIELD, "  Ana  ", target_user=target)
        self.assertEqual(calls, [("@b:test", "Ana", "refused_score_self_harm")])
        self.assertEqual(self.saved, [])

    async def test_renaming_disabled_skips_the_check(self) -> None:
        # enable_set_displayname: false refuses a non-admin rename itself;
        # a first name is still allowed, so that one is checked.
        self.enable_set_displayname = False
        checker = _checker(_scores(sexual=0.9))
        install_name_check_patch(checker)
        await self._dispatch(DISPLAYNAME_FIELD, "Ana", by_admin=False)
        self.assertEqual(checker._moderate.calls, [])  # type: ignore[attr-defined]
        self.stored_display_name = None
        with self.assertRaises(NameRefusedError):
            await self._dispatch(DISPLAYNAME_FIELD, "Ana", by_admin=False)

    async def _dispatch(
        self,
        field_name: str,
        new_value: Any,
        *,
        target_user: Optional[UserID] = None,
        by_admin: bool = True,
    ) -> None:
        await self._handler().dispatch_set_profile_field(
            target_user=target_user or self.user,
            requester=self.requester,
            field_name=field_name,
            new_value=new_value,
            by_admin=by_admin,
            propagate=False,
        )

    async def test_saves_synapse_refuses_skip_the_check(self) -> None:
        # Another user's name, a remote user and an over-long name are left
        # to Synapse's own error and never cost a moderation call.
        checker = _checker(_scores(sexual=0.9))
        install_name_check_patch(checker)
        await self._dispatch(
            DISPLAYNAME_FIELD,
            "Ana",
            target_user=UserID.from_string("@b:test"),
            by_admin=False,
        )
        await self._dispatch(
            DISPLAYNAME_FIELD, "Ana", target_user=UserID.from_string("@a:remote")
        )
        await self._dispatch(DISPLAYNAME_FIELD, "a" * 257)
        self.assertEqual(checker._moderate.calls, [])  # type: ignore[attr-defined]
        self.assertEqual(len(self.saved), 3)

    async def test_own_name_without_admin_is_checked(self) -> None:
        checker = _checker(_scores(sexual=0.9))
        install_name_check_patch(checker)
        with self.assertRaises(NameRefusedError):
            await self._dispatch(DISPLAYNAME_FIELD, "Ana", by_admin=False)
        self.assertEqual(self.saved, [])

    async def test_refused_display_name_is_not_saved(self) -> None:
        install_name_check_patch(_checker(_scores(sexual=0.9)))
        with self.assertRaises(NameRefusedError):
            await self._dispatch(DISPLAYNAME_FIELD, "Ana")
        self.assertEqual(self.saved, [])

    async def test_allowed_name_is_forwarded_unchanged(self) -> None:
        checker = _checker(_scores())
        install_name_check_patch(checker)
        await self._dispatch(DISPLAYNAME_FIELD, "  Ana  ")
        self.assertEqual(checker._moderate.calls, ["Ana"])  # type: ignore[attr-defined]
        self.assertEqual(
            self.saved,
            [
                {
                    "target_user": self.user,
                    "requester": self.requester,
                    "field_name": DISPLAYNAME_FIELD,
                    "new_value": "  Ana  ",
                    "by_admin": True,
                    "propagate": False,
                }
            ],
        )

    async def test_other_fields_and_cleared_names_are_not_checked(self) -> None:
        checker = _checker(_scores(sexual=0.9))
        install_name_check_patch(checker)
        await self._dispatch(ProfileFields.AVATAR_URL, "mxc://test/a")
        await self._dispatch(DISPLAYNAME_FIELD, "")
        await self._dispatch(DISPLAYNAME_FIELD, "   ")
        self.assertEqual(len(self.saved), 3)
        self.assertEqual(checker._moderate.calls, [])  # type: ignore[attr-defined]

    async def test_reinstall_does_not_double_wrap(self) -> None:
        install_name_check_patch(_checker(_scores()))
        checker = _checker(_scores())
        install_name_check_patch(checker)
        await self._dispatch(DISPLAYNAME_FIELD, "Ana")
        self.assertEqual(checker._moderate.calls, ["Ana"])  # type: ignore[attr-defined]
        self.assertEqual(len(self.saved), 1)


class TestNameCheckConfig(unittest.TestCase):
    def tearDown(self) -> None:
        reset_name_check_patch_for_tests()

    def test_off_by_default(self) -> None:
        config = PangeaChat.parse_config(_base_config())
        self.assertFalse(config.name_checks_enabled)
        configure_name_checks(config, api=None)
        self.assertFalse(hasattr(ProfileHandler, "_pangea_name_checker"))

    def test_rejects_unknown_keys(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown keys"):
            PangeaChat.parse_config(_base_config(enabeld=True))

    def test_enabled_needs_moderation_service(self) -> None:
        config = _base_config(enabled=True)
        del config["moderation"]
        with self.assertRaisesRegex(ValueError, "choreo_base_url"):
            PangeaChat.parse_config(config)

    def test_rejects_bad_timeout(self) -> None:
        for key in ("request_timeout_seconds", "names_check_timeout_seconds"):
            for bad in (0, -1, True, "5"):
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    PangeaChat.parse_config(_base_config(**{key: bad}))

    def test_names_check_has_its_own_longer_timeout(self) -> None:
        config = PangeaChat.parse_config(_base_config())
        self.assertEqual(config.name_checks_request_timeout_seconds, 5.0)
        self.assertEqual(config.name_checks_names_check_timeout_seconds, 8.0)
        config = PangeaChat.parse_config(_base_config(names_check_timeout_seconds=3))
        self.assertEqual(config.name_checks_names_check_timeout_seconds, 3.0)

    def test_refuses_unaudited_synapse(self) -> None:
        config = PangeaChat.parse_config(_base_config(enabled=True))
        with patch("synapse.__version__", "1.160.0"):
            with self.assertRaisesRegex(ValueError, "audited for Synapse 1.159.0"):
                configure_name_checks(config, api=None)

    def test_refuses_config_contradicting_code_audit(self) -> None:
        config = PangeaChat.parse_config(
            _base_config(enabled=True, require_synapse_version="1.158.0")
        )
        with self.assertRaisesRegex(ValueError, "audited for Synapse 1.159.0"):
            configure_name_checks(config, api=None)

    @staticmethod
    def _api(*, allow_per_room_profiles: bool = False, oidc_providers: Any = ()) -> Any:
        return SimpleNamespace(
            http_client=SimpleNamespace(agent=object()),
            _hs=SimpleNamespace(
                get_clock=lambda: object(),
                # What the self-harm incident recorder reads when it is built.
                get_datastores=lambda: SimpleNamespace(
                    main=SimpleNamespace(get_room_max_stream_ordering=lambda: 0)
                ),
                get_storage_controllers=lambda: SimpleNamespace(),
                config=SimpleNamespace(
                    server=SimpleNamespace(
                        allow_per_room_profiles=allow_per_room_profiles
                    ),
                    oidc=SimpleNamespace(oidc_providers=tuple(oidc_providers)),
                    saml2=SimpleNamespace(saml2_enabled=False),
                    cas=SimpleNamespace(cas_enabled=False),
                ),
            ),
        )

    @staticmethod
    def _provider(idp_id: str, *, template: bool, confirm: bool) -> Any:
        return SimpleNamespace(
            idp_id=idp_id,
            # The two fields of Synapse's JinjaOidcMappingConfig the guard reads.
            user_mapping_provider_config=SimpleNamespace(
                localpart_template="{{ user.given_name }}" if template else None,
                confirm_localpart=confirm,
            ),
        )

    def test_refuses_a_provider_that_skips_the_username_page(self) -> None:
        config = PangeaChat.parse_config(_base_config(enabled=True))
        providers = [
            self._provider("oidc-google", template=True, confirm=False),
            self._provider("oidc-apple", template=True, confirm=True),
            self._provider("oidc-picker", template=False, confirm=False),
        ]
        with self.assertRaisesRegex(ValueError, r"Providers: oidc-google$"):
            configure_name_checks(config, self._api(oidc_providers=providers))
        self.assertFalse(hasattr(ProfileHandler, "_pangea_name_checker"))

    def test_refuses_a_provider_it_cannot_read(self) -> None:
        config = PangeaChat.parse_config(_base_config(enabled=True))
        custom = SimpleNamespace(idp_id="oidc-custom", user_mapping_provider_config={})
        with self.assertRaisesRegex(ValueError, "oidc-custom"):
            configure_name_checks(config, self._api(oidc_providers=[custom]))

    def test_refuses_while_per_room_profiles_are_allowed(self) -> None:
        config = PangeaChat.parse_config(_base_config(enabled=True))
        with self.assertRaisesRegex(ValueError, "allow_per_room_profiles"):
            configure_name_checks(config, self._api(allow_per_room_profiles=True))
        self.assertFalse(hasattr(ProfileHandler, "_pangea_name_checker"))

    def test_self_harm_recording_is_off_until_configured(self) -> None:
        """The dashboard refuses a name incident until it knows the kind, and
        one open refusal stops every Safety page reading as up to date."""
        config = PangeaChat.parse_config(_base_config(enabled=True))
        self.assertFalse(config.name_checks_record_self_harm_incidents)
        checker = configure_name_checks(config, self._api())
        assert checker is not None
        self.assertIsNone(checker._record_self_harm)

    def test_self_harm_recording_when_configured(self) -> None:
        config = PangeaChat.parse_config(
            _base_config(enabled=True, record_self_harm_incidents=True)
        )
        checker = configure_name_checks(config, self._api())
        assert checker is not None
        self.assertIsNotNone(checker._record_self_harm)

    def test_self_harm_recording_must_be_a_boolean(self) -> None:
        with self.assertRaises(ValueError):
            PangeaChat.parse_config(
                _base_config(enabled=True, record_self_harm_incidents="yes")
            )

    def test_installs_when_enabled(self) -> None:
        config = PangeaChat.parse_config(_base_config(enabled=True))
        configure_name_checks(config, self._api())
        self.assertIsInstance(
            ProfileHandler._pangea_name_checker, NameChecker  # type: ignore[attr-defined]
        )


class TestPinnedSynapse(unittest.TestCase):
    """Fails when the Synapse internals the wrapper relies on move. On an
    upgrade: re-read every display-name save path, then bump
    AUDITED_SYNAPSE_VERSION and these expectations together."""

    def test_running_audited_synapse(self) -> None:
        self.assertEqual(synapse.__version__.split(" ")[0], AUDITED_SYNAPSE_VERSION)

    def test_dispatch_signature(self) -> None:
        params = inspect.signature(ProfileHandler.dispatch_set_profile_field).parameters
        self.assertEqual(
            list(params),
            [
                "self",
                "target_user",
                "requester",
                "field_name",
                "new_value",
                "by_admin",
                "propagate",
            ],
        )
        for name in list(params)[1:]:
            self.assertEqual(params[name].kind, inspect.Parameter.KEYWORD_ONLY)

    def test_displayname_field_name(self) -> None:
        self.assertEqual(ProfileFields.DISPLAYNAME, DISPLAYNAME_FIELD)

    def test_every_display_name_save_goes_through_dispatch(self) -> None:
        # set_displayname is only reached from set_field, and set_field only
        # from dispatch_set_profile_field and the replication endpoint that
        # dispatch calls on another worker. A new caller of either would save
        # a name without the check.
        root = pathlib.Path(synapse.__file__).parent
        callers: Dict[str, Set[str]] = {"set_displayname": set(), "set_field": set()}
        pattern = re.compile(r"\.(set_displayname|set_field)\(")
        for path in root.rglob("*.py"):
            for line in path.read_text(encoding="utf-8").splitlines():
                match = pattern.search(line)
                if match and "def " not in line:
                    callers[match.group(1)].add(str(path.relative_to(root)))
        self.assertEqual(callers["set_displayname"], {"handlers/profile.py"})
        self.assertEqual(
            callers["set_field"],
            {"handlers/profile.py", "replication/http/profile.py"},
        )


class TestPinnedSignInMapping(unittest.TestCase):
    """The sign-in guard reads two fields of Synapse's default OIDC mapping
    config and relies on when Synapse shows the username page. Read as
    source: importing `synapse.handlers.oidc` needs authlib."""

    def test_mapping_fields_and_page_rule(self) -> None:
        root = pathlib.Path(synapse.__file__).parent
        oidc = (root / "handlers/oidc.py").read_text(encoding="utf-8")
        self.assertIn("    localpart_template: Template | None\n", oidc)
        self.assertIn("    confirm_localpart: bool = False\n", oidc)
        sso = (root / "handlers/sso.py").read_text(encoding="utf-8")
        self.assertIn(
            "and (attributes.localpart is None or attributes.confirm_localpart "
            "is True)",
            sso,
        )


class TestPinnedRegistrationPaths(unittest.TestCase):
    """Names written at registration skip the wrapped save. These are every
    route that passes one in Synapse 1.159; a new one fails here, so its
    name gets checked or the gap gets recorded."""

    @staticmethod
    def _files_matching(pattern: str) -> Set[str]:
        root = pathlib.Path(synapse.__file__).parent
        return {
            str(path.relative_to(root))
            for path in root.rglob("*.py")
            if re.search(pattern, path.read_text(encoding="utf-8"))
        }

    def test_register_user_callers(self) -> None:
        # Every route that creates an account, whether or not it passes a
        # name today: a new one fails here.
        self.assertEqual(
            self._files_matching(r"\.register_user\("),
            {
                "handlers/register.py",
                "handlers/sso.py",
                "module_api/__init__.py",
                "rest/admin/users.py",
                "rest/client/login.py",
                "rest/client/register.py",
                "rest/synapse/mas/users.py",
            },
        )

    def test_profile_created_with_a_name(self) -> None:
        # Where the stored first name is written, below register_user.
        self.assertEqual(
            self._files_matching(r"create_profile_with_displayname=\w"),
            {
                "handlers/register.py",
                "replication/http/register.py",
            },
        )


if __name__ == "__main__":
    unittest.main()
