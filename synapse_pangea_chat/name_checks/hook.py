"""Check every display name before Synapse saves it.

Design: .github/instructions/name-checks.instructions.md.

**Why a patch of private Synapse code.** Synapse's only profile callback,
`on_profile_update`, runs after the name is saved and ignores what it raises,
and a module cannot take over one standard client path. In Synapse 1.159 every
display-name save - the client API, the admin API, SSO profile updates at
login and the module API - goes through `ProfileHandler.
dispatch_set_profile_field`, so wrapping that one method checks them all, and
a refusal reaches any Matrix client as an ordinary error from the standard
endpoint. The method is private, so the wrapper follows the delayed-push rule:
off unless configured, refused at boot on any Synapse but the audited one, and
re-audited on every upgrade (`test_name_check_unit` pins the signature and the
callers). On a worker that dispatches by replication, the wrapper runs on that
worker before the request leaves it.

**What it does not cover.** A display name written at registration is stored
with the new account, not through this method: SSO sign-up, admin-API and
module-API user creation, password providers, JWT login and MAS all pass
`default_display_name` to `register_user`, and email sign-up stores the
username as the first name. That check is separate, and
`test_name_check_unit` pins the list of those callers. Per-chat names
(`allow_per_room_profiles`) never reach the profile at all; the homeserver
config turns them off.

**SSO profile updates at login.** If `sso.update_profile_information` is ever
turned on, a Google name this check refuses raises out of the login flow and
blocks that person's login. It is off in our config; turning it on needs a
fallback here first.
"""

from __future__ import annotations

import logging
from typing import (
    Any,
    Awaitable,
    Callable,
    Iterable,
    List,
    Mapping,
    Optional,
    Protocol,
)

from synapse.api.errors import Codes, SynapseError
from synapse.handlers.profile import MAX_DISPLAYNAME_LEN, ProfileHandler

from synapse_pangea_chat.moderation.choreo_client import (
    NAME_CHECK_NOT_CHECKED,
    NAME_CHECK_REFUSED,
    NAME_CHECK_UNKNOWN_REASON,
    check_name,
    moderate_text,
)
from synapse_pangea_chat.moderation.compat import reraise_if_cancelled
from synapse_pangea_chat.moderation.courses import ChatCourses
from synapse_pangea_chat.moderation.incidents import IncidentStore
from synapse_pangea_chat.moderation.log_safety import report_failure
from synapse_pangea_chat.moderation.recorder import IncidentRecorder
from synapse_pangea_chat.moderation.refusal import AUTOMATED_FIELD, REASON_FIELD
from synapse_pangea_chat.name_checks.rule import (
    NameVerdict,
    score_verdict,
    word_list_verdict,
)
from synapse_pangea_chat.synapse_version import require_audited_synapse_version

logger = logging.getLogger("synapse.module.synapse_pangea_chat.name_checks.hook")

AUDITED_SYNAPSE_VERSION = "1.159.0"
"""The exact Synapse version whose `ProfileHandler.dispatch_set_profile_field`
the wrapper below was read against: its keyword-only signature, the
`displayname` field name, and that every display-name save calls it."""

#: The profile field Synapse stores a display name under (`ProfileFields.
#: DISPLAYNAME`), as a literal so a rename upstream fails the pinned test.
DISPLAYNAME_FIELD = "displayname"

#: The one rule a client is told fired. A single value for every refusal, so
#: the answer cannot be used to tell which list or category caught a name.
NAME_REFUSED_RULE = "name_not_allowed"

#: Shown to the person whose name was refused. Plain words for a language
#: learner who may be a minor: what happened, that an automatic filter decided
#: (DSA Art. 17), what to do, and the redress that exists in a classroom. It
#: never names the word that matched.
NAME_REFUSED_MESSAGE = (
    "Your name was not saved. An automatic filter does not allow this name. "
    "Please choose another name. If you think this is a mistake, tell your "
    "teacher."
)
USERNAME_REFUSED_MESSAGE = (
    "An automatic filter does not allow this username. Please choose another "
    "username. If you think this is a mistake, tell your teacher."
)

#: How long a name save waits for moderation before it saves on the word
#: lists alone. Shorter than chat's background timeout: a person is waiting.
DEFAULT_REQUEST_TIMEOUT_SECONDS = 5.0
#: How long a save waits for the choreographer's names-only check. Its own
#: model call takes about 1.6 s and gets far longer on the choreographer's
#: side, so it needs more room than the scores call (about 1 s); past this
#: the name is saved on the checks that answered, and reported.
DEFAULT_NAMES_CHECK_TIMEOUT_SECONDS = 8.0

_ORIGINAL_DISPATCH_ATTR = "_pangea_name_checks_original_dispatch"
_CHECKER_ATTR = "_pangea_name_checker"


class NameChecksConfigProtocol(Protocol):
    @property
    def name_checks_enabled(self) -> bool:
        ...

    @property
    def name_checks_require_synapse_version(self) -> str:
        ...

    @property
    def name_checks_refuse_on_full_word_list(self) -> bool:
        ...

    @property
    def name_checks_record_self_harm_incidents(self) -> bool:
        ...

    @property
    def name_checks_score_limits(self) -> Mapping[str, float]:
        ...

    @property
    def name_checks_request_timeout_seconds(self) -> float:
        ...

    @property
    def name_checks_names_check_timeout_seconds(self) -> float:
        ...

    @property
    def moderation_choreo_base_url(self) -> Optional[str]:
        ...

    @property
    def moderation_choreo_access_token(self) -> Optional[str]:
        ...

    @property
    def moderation_tier1_phone_regions(self) -> Iterable[str]:
        ...


#: Records a display name refused as self-harm: (user id, name, verdict code).
#: Schedules the write and returns at once; the refusal never waits on it.
RecordSelfHarm = Callable[[str, str, str], None]

Moderate = Callable[[str], Awaitable[Optional[Mapping[str, Any]]]]
"""One moderation call: the service's result, or None when it gave no verdict."""

#: What a name is, for `/choreo/name_check`: a username carries `_` and `.`
#: where a display name has spaces.
DISPLAY_NAME = "display_name"
USERNAME = "username"

JudgeName = Callable[[str, str], Awaitable[Optional[Mapping[str, Any]]]]
"""One `/choreo/name_check` call for (name, kind): `{"verdict", "reason"}`
with a verdict of allowed or refused, or None when it gave no verdict."""


class NameRefusedError(SynapseError):
    """The standard endpoint's answer to a refused name: 403 M_FORBIDDEN,
    with the sentence and the same machine-readable fields chat's refusal
    carries, so a client can show it in the person's own language."""

    def __init__(self, message: str = NAME_REFUSED_MESSAGE) -> None:
        super().__init__(
            403,
            message,
            Codes.FORBIDDEN,
            additional_fields={REASON_FIELD: NAME_REFUSED_RULE, AUTOMATED_FIELD: True},
        )


class NameChecker:
    """Decides one name: the word lists, then moderation's scores, then the
    choreographer's check written for names. The first to refuse decides."""

    def __init__(
        self,
        *,
        moderate: Moderate,
        judge: JudgeName,
        score_limits: Mapping[str, float],
        refuse_on_full_word_list: bool,
        phone_regions: Iterable[str],
        record_self_harm: Optional[RecordSelfHarm] = None,
    ) -> None:
        self._moderate = moderate
        self._record_self_harm = record_self_harm
        self._judge = judge
        #: Which call gave no verdict on the last unverified name, for its
        #: Sentry tag. Set and read within one `reported_verdict`.
        self._unanswered = ""
        self._score_limits = dict(score_limits)
        self._refuse_on_full_word_list = refuse_on_full_word_list
        self._phone_regions = list(phone_regions)

    async def verdict(
        self, name: str, kind: str, *, as_written: Optional[str] = None
    ) -> NameVerdict:
        """`kind` is `DISPLAY_NAME` or `USERNAME`. `name` is what the word
        lists and scores read; `as_written`, when given, is what the
        names-only check reads instead: a username as the person typed it
        ("mike_hawk"), the form that check was built and measured on, where
        the lists need its words apart ("mike hawk")."""
        listed = word_list_verdict(
            name,
            phone_regions=self._phone_regions,
            refuse_on_full_word_list=self._refuse_on_full_word_list,
        )
        if listed is not None:
            return listed
        scored = await self._moderate(name)
        if scored is not None:
            by_score = score_verdict(scored, self._score_limits)
            if by_score.refused:
                return by_score
        judged = await self._judge(as_written or name, kind)
        if judged is not None and judged["verdict"] == NAME_CHECK_REFUSED:
            if judged["reason"] == "self_harm":
                return NameVerdict.REFUSED_NAME_CHECK_SELF_HARM
            return NameVerdict.REFUSED_NAME_CHECK
        if scored is None or judged is None:
            # Something that should have looked at the name did not; what
            # did look passed it. Which one is a tag, never the name.
            self._unanswered = "scores" if scored is None else "names_check"
            if scored is None and judged is None:
                self._unanswered = "both"
            return NameVerdict.ALLOWED_UNVERIFIED
        return NameVerdict.ALLOWED

    async def reported_verdict(
        self, name: str, *, kind: str, as_written: Optional[str] = None
    ) -> NameVerdict:
        """`verdict`, with the outage path reported and a refusal logged by
        its code. Never logs or reports the name or the account."""
        self._unanswered = ""
        verdict = await self.verdict(name, kind, as_written=as_written)
        if verdict is NameVerdict.ALLOWED_UNVERIFIED:
            report_failure(
                "name_check_unverified",
                "Name check: a moderation check gave no verdict; name saved "
                "on the checks that answered",
                level="warning",
                tags={"unanswered": self._unanswered or "unknown"},
            )
        if verdict.refused:
            logger.info("name check refused a %s: %s", kind, verdict.value)
        return verdict

    async def require_allowed(
        self, name: str, *, user_id: Optional[str] = None
    ) -> None:
        """Raise `NameRefusedError` for a refused display name. A name refused
        as self-harm is also recorded for `user_id`'s teachers first."""
        verdict = await self.reported_verdict(name, kind=DISPLAY_NAME)
        if not verdict.refused:
            return
        if verdict.self_harm and user_id is not None and self._record_self_harm:
            try:
                self._record_self_harm(user_id, name, verdict.value)
            # silent-ok: the name is refused below either way; reported to Sentry by type
            except Exception as exc:
                reraise_if_cancelled(exc)
                report_failure(
                    "name_check_self_harm_record_failed",
                    "Name check: a self-harm name was refused but its Safety "
                    "page record could not be scheduled",
                    exc,
                )
        raise NameRefusedError()


def choreo_moderate(
    *, agent: Any, clock: Any, base_url: str, access_token: str, timeout_seconds: float
) -> Moderate:
    """The choreographer's moderation call, with no verdict on any failure.

    Called directly rather than through chat's `ChoreoChecker`, so name saves
    do not count toward chat's moderation metrics or trip its breaker. Name
    saves are rare enough that a timeout per save during an outage is the
    whole cost.
    """

    async def moderate(name: str) -> Optional[Mapping[str, Any]]:
        try:
            result = await moderate_text(
                name,
                base_url=base_url,
                access_token=access_token,
                agent=agent,
                clock=clock,
                timeout_seconds=timeout_seconds,
            )
        # silent-ok: no verdict is the documented outage path; the caller saves on the word lists and reports it
        except Exception as exc:
            reraise_if_cancelled(exc)
            logger.warning("name check moderation call failed (%s)", type(exc).__name__)
            return None
        if result.get("evaluated") is False:
            # The choreographer answers 200 with `evaluated: false` when its
            # provider is down: no verdict, not a clean one.
            return None
        return result

    return moderate


def choreo_judge_name(
    *, agent: Any, clock: Any, base_url: str, access_token: str, timeout_seconds: float
) -> JudgeName:
    """The choreographer's check written for names, with no verdict on any
    failure or on `not_checked`. Like `choreo_moderate`, called directly so
    name saves stay out of chat's moderation metrics and breaker."""

    async def judge(name: str, kind: str) -> Optional[Mapping[str, Any]]:
        try:
            result = await check_name(
                name,
                kind,
                base_url=base_url,
                access_token=access_token,
                agent=agent,
                clock=clock,
                timeout_seconds=timeout_seconds,
            )
        # silent-ok: no verdict is the documented outage path; the caller saves on the checks that answered and reports it
        except Exception as exc:
            reraise_if_cancelled(exc)
            logger.warning("name check call failed (%s)", type(exc).__name__)
            return None
        if result["verdict"] == NAME_CHECK_NOT_CHECKED:
            # No model judged the name: no verdict, not a clean one.
            return None
        if result["reason"] == NAME_CHECK_UNKNOWN_REASON:
            # A model refused the name for a reason newer than this module.
            # The refusal stands; the vocabulary gap is reported.
            report_failure(
                "name_check_unknown_reason",
                "Name check: the names-only check refused with a reason this "
                "module does not know; refusal kept",
                level="warning",
            )
        return result

    return judge


def configure_name_checks(
    config: NameChecksConfigProtocol, api: Any
) -> Optional[NameChecker]:
    """Install the wrapper when enabled, and return the checker the sign-up
    checks share; None when name checks are off."""
    if not config.name_checks_enabled:
        return None
    require_audited_synapse_version(
        "name_checks",
        required_version=config.name_checks_require_synapse_version,
        audited_version=AUDITED_SYNAPSE_VERSION,
    )
    # A per-room name (in an m.room.member event) never reaches the profile,
    # so it would skip this check entirely. Refuse to start until the
    # homeserver config turns per-room profiles off.
    if api._hs.config.server.allow_per_room_profiles:
        raise ValueError(
            "name_checks needs allow_per_room_profiles: false in the "
            "homeserver config; a per-room display name would skip the check"
        )
    unconfirmed = sign_in_providers_without_username_page(api._hs.config)
    if unconfirmed:
        raise ValueError(
            "name_checks needs every sign-in provider to show the username "
            "page (confirm_localpart: true); without it a refused username "
            "is a dead end the person can never get past. Providers: "
            + ", ".join(unconfirmed)
        )
    # Config parsing refuses name_checks without these; repeated here so a
    # config built some other way cannot install a checker that calls nowhere.
    if (
        not config.moderation_choreo_base_url
        or not config.moderation_choreo_access_token
    ):
        raise ValueError(
            "name_checks needs moderation.choreo_base_url and "
            "moderation.choreo_access_token"
        )
    checker = NameChecker(
        moderate=choreo_moderate(
            agent=api.http_client.agent,
            clock=api._hs.get_clock(),
            base_url=config.moderation_choreo_base_url,
            access_token=config.moderation_choreo_access_token,
            timeout_seconds=config.name_checks_request_timeout_seconds,
        ),
        judge=choreo_judge_name(
            agent=api.http_client.agent,
            clock=api._hs.get_clock(),
            base_url=config.moderation_choreo_base_url,
            access_token=config.moderation_choreo_access_token,
            timeout_seconds=config.name_checks_names_check_timeout_seconds,
        ),
        score_limits=config.name_checks_score_limits,
        refuse_on_full_word_list=config.name_checks_refuse_on_full_word_list,
        phone_regions=config.moderation_tier1_phone_regions,
        record_self_harm=(
            _self_harm_recorder(api)
            if config.name_checks_record_self_harm_incidents
            else None
        ),
    )
    install_name_check_patch(checker)
    return checker


def _self_harm_recorder(api: Any) -> RecordSelfHarm:
    """Writes a self-harm name to the Safety page record of every course its
    learner is in, through moderation's own incident recorder."""
    recorder = IncidentRecorder(
        api._hs, IncidentStore(api._hs), ChatCourses.from_homeserver(api._hs)
    )
    return recorder.record_refused_name


def sign_in_providers_without_username_page(hs_config: Any) -> List[str]:
    """The sign-in providers whose new users never see Synapse's username
    page, so a refused username can only fail and fail again.

    In 1.159 the page is skipped only when the mapping fills in a username
    and does not ask to confirm it (`SsoHandler._get_url_for_next_new_user_step`).
    A provider whose mapping cannot be read here (a custom mapping class,
    SAML, CAS) is listed too: unknown counts as no page.
    """
    unconfirmed: List[str] = []
    for provider in hs_config.oidc.oidc_providers:
        # Read by attribute: importing `synapse.handlers.oidc` needs authlib,
        # which a homeserver without OIDC may not have. These two fields are
        # `JinjaOidcMappingConfig`'s, the default mapping's.
        mapping = provider.user_mapping_provider_config
        if not (
            hasattr(mapping, "localpart_template")
            and hasattr(mapping, "confirm_localpart")
        ):
            unconfirmed.append(provider.idp_id)
        elif mapping.localpart_template is not None and not mapping.confirm_localpart:
            unconfirmed.append(provider.idp_id)
    if hs_config.saml2.saml2_enabled:
        unconfirmed.append("saml")
    if hs_config.cas.cas_enabled:
        unconfirmed.append("cas")
    return unconfirmed


def install_name_check_patch(checker: NameChecker) -> None:
    if not hasattr(ProfileHandler, _ORIGINAL_DISPATCH_ATTR):
        setattr(
            ProfileHandler,
            _ORIGINAL_DISPATCH_ATTR,
            ProfileHandler.dispatch_set_profile_field,
        )
        ProfileHandler.dispatch_set_profile_field = _checked_dispatch_set_profile_field  # type: ignore[method-assign]
    setattr(ProfileHandler, _CHECKER_ATTR, checker)
    logger.info(
        "Pangea name checks enabled: require_synapse_version=%s",
        AUDITED_SYNAPSE_VERSION,
    )


def reset_name_check_patch_for_tests() -> None:
    """Restore the original method. For isolated unit tests only."""
    original = getattr(ProfileHandler, _ORIGINAL_DISPATCH_ATTR, None)
    if original is None:
        return
    ProfileHandler.dispatch_set_profile_field = original  # type: ignore[method-assign]
    delattr(ProfileHandler, _ORIGINAL_DISPATCH_ATTR)
    if hasattr(ProfileHandler, _CHECKER_ATTR):
        delattr(ProfileHandler, _CHECKER_ATTR)


async def _checked_dispatch_set_profile_field(self: Any, **kwargs: Any) -> None:
    """`dispatch_set_profile_field`, refusing a display name the check refuses.

    Keyword-only, as upstream's is, and forwarded unchanged. An empty name
    clears the display name and is not checked; Synapse strips the name
    before saving, so the stripped name is what is checked.

    A save Synapse refuses on its own (another user's name, a remote user, a
    name over its length limit) goes straight to Synapse, so it gets
    Synapse's own error and costs no moderation call.
    """
    new_value = kwargs.get("new_value")
    if (
        kwargs.get("field_name") == DISPLAYNAME_FIELD
        and isinstance(new_value, str)
        and new_value.strip()
        and await _synapse_would_accept(self, kwargs, new_value)
    ):
        checker: NameChecker = getattr(type(self), _CHECKER_ATTR)
        await checker.require_allowed(
            new_value.strip(), user_id=kwargs["target_user"].to_string()
        )
    original = getattr(type(self), _ORIGINAL_DISPATCH_ATTR)
    await original(self, **kwargs)


async def _synapse_would_accept(
    handler: Any, kwargs: Mapping[str, Any], name: str
) -> bool:
    """Synapse's own preconditions in `set_displayname` (1.159), checked first
    so a request it would refuse anyway never reaches moderation."""
    # Both are required keywords upstream, so a missing one is a TypeError
    # from Synapse rather than a case to handle here.
    target_user = kwargs["target_user"]
    requester = kwargs["requester"]
    if not handler.hs.is_mine(target_user):
        return False
    by_admin = kwargs.get("by_admin", False)
    if not by_admin and target_user != requester.user:
        return False
    if len(name) > MAX_DISPLAYNAME_LEN:
        return False
    if not by_admin and not handler.hs.config.registration.enable_set_displayname:
        # Synapse refuses a change, but still allows a first name.
        profile = await handler.store.get_profileinfo(target_user)
        if profile.display_name:
            return False
    return True
