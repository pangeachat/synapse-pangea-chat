"""Which display names are refused: the word lists, then the moderation scores
(the choreographer's names-only check runs after these; see `hook.py`).

Design: .github/instructions/name-checks.instructions.md. The limits below are
the first proposal from the client#10023 trial and wait on moderation's owner;
the whole feature is off until configured, so they change nothing yet.

Why names need their own limits rather than chat's: a bare name gives the
moderation model little context, so a bad name scores far lower than a bad
sentence. Chat's limits refused 40 of 170 bad trial names; these refused 80,
and 15 of 133 on a second list the limits were not chosen from. Joke names and
hate codes ("1488") pass at any limit that does not also refuse real names.
"""

from __future__ import annotations

import enum
import logging
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

from synapse_pangea_chat.moderation.categories import (
    PROVIDER_CATEGORIES,
    UNKNOWN_CATEGORY,
    normalize_category,
)
from synapse_pangea_chat.moderation.compat import reraise_if_cancelled
from synapse_pangea_chat.moderation.log_safety import error_site, report_failure
from synapse_pangea_chat.moderation.profanity import contains_profanity
from synapse_pangea_chat.moderation.severity import readable_score
from synapse_pangea_chat.moderation.tier1_prefilter import Tier1RuleError, check_text

logger = logging.getLogger("synapse.module.synapse_pangea_chat.name_checks.rule")

#: A score at or above its category's limit refuses the name. Exact category
#: only: a subcategory such as `harassment/threatening` is not loosened to its
#: family's limit, it falls to the default with every other category.
DEFAULT_SCORE_LIMITS: Dict[str, float] = {
    "sexual": 0.4,
    "hate": 0.4,
    "harassment": 0.5,
    "violence": 0.5,
    # Every other category, self-harm included: the design doc refuses a
    # name that reads as self-harm, and records it for the student's
    # teachers (`hook.NameChecker.require_allowed`).
    UNKNOWN_CATEGORY: 0.1,
}

#: Every key an operator may set.
CONFIGURABLE_LIMIT_KEYS: Tuple[str, ...] = tuple(
    sorted(PROVIDER_CATEGORIES | {UNKNOWN_CATEGORY})
)


class NameVerdict(enum.Enum):
    """What decided a name. The value is a bounded code for logs and Sentry,
    never the name."""

    ALLOWED = "allowed"
    #: Moderation gave no verdict and the word lists passed the name: saved,
    #: and reported, because nothing but the lists looked at it.
    ALLOWED_UNVERIFIED = "allowed_unverified"
    REFUSED_SHORT_LIST = "refused_short_list"
    REFUSED_FULL_LIST = "refused_full_list"
    REFUSED_SCORE = "refused_score"
    #: A self-harm category reached its limit: kept apart so the refusal is
    #: also recorded on the student's courses' Safety pages.
    REFUSED_SCORE_SELF_HARM = "refused_score_self_harm"
    #: The choreographer's check written for names (`/choreo/name_check`).
    REFUSED_NAME_CHECK = "refused_name_check"
    #: The same check, for a name that reads as self-harm: kept apart so the
    #: refusal is also recorded on the student's courses' Safety pages.
    REFUSED_NAME_CHECK_SELF_HARM = "refused_name_check_self_harm"

    @property
    def refused(self) -> bool:
        return self.value.startswith("refused_")

    @property
    def self_harm(self) -> bool:
        return self.value.endswith("_self_harm")


def validate_score_limits(raw: Any) -> Dict[str, float]:
    """The configured limits merged over the defaults, or raise."""
    if raw is None:
        return dict(DEFAULT_SCORE_LIMITS)
    if not isinstance(raw, dict):
        raise ValueError('Config "name_checks.score_limits" must be an object')
    limits = dict(DEFAULT_SCORE_LIMITS)
    for key, value in raw.items():
        if key not in CONFIGURABLE_LIMIT_KEYS:
            raise ValueError(
                f'Config "name_checks.score_limits" has unknown category {key!r}'
            )
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f'Config "name_checks.score_limits.{key}" must be a number'
            )
        if not 0.0 <= float(value) <= 1.0:
            raise ValueError(
                f'Config "name_checks.score_limits.{key}" must be between 0 and 1'
            )
        limits[key] = float(value)
    return limits


def word_list_verdict(
    name: str, *, phone_regions: Iterable[str], refuse_on_full_word_list: bool
) -> Optional[NameVerdict]:
    """A refusal from the word lists, or None when they pass the name or
    could not run. A list that fails is not a pass: the caller still asks
    moderation, and the failure is logged by type and site only."""
    try:
        if check_text(name, phone_regions) is not None:
            return NameVerdict.REFUSED_SHORT_LIST
    # silent-ok: reported to Sentry below; moderation still decides the name
    except Tier1RuleError as exc:
        report_failure(
            "name_check_short_list_failed",
            "Name check: the short word list failed; moderation decides alone",
            exc,
        )
    if not refuse_on_full_word_list:
        return None
    try:
        if contains_profanity(name):
            return NameVerdict.REFUSED_FULL_LIST
    # silent-ok: reported to Sentry by type and site; moderation still decides the name
    except Exception as exc:
        reraise_if_cancelled(exc)
        logger.warning(
            "name check full word list failed at %s (%s); moderation decides",
            error_site(exc),
            type(exc).__name__,
        )
        report_failure(
            "name_check_full_list_failed",
            "Name check: the full word list failed; moderation decides alone",
            exc,
        )
    return None


def score_verdict(
    result: Mapping[str, Any], limits: Mapping[str, float]
) -> NameVerdict:
    """Refused when any category scores at or above its limit; refused for
    self-harm when any self-harm category does, whatever else also did, so
    a name that reads as self-harm always reaches the student's teachers.

    A response with no usable score for any category falls back to the
    service's own `flagged`, as chat does: no scores is not evidence that a
    name is clean.
    """
    scores = result.get("category_scores")
    any_readable = False
    refused = False
    for category in sorted(PROVIDER_CATEGORIES):
        score = readable_score(scores, category)
        if score is None:
            continue
        any_readable = True
        if score >= limits.get(category, limits[UNKNOWN_CATEGORY]):
            if normalize_category(category) == "self_harm":
                return NameVerdict.REFUSED_SCORE_SELF_HARM
            refused = True
    if refused or (not any_readable and result.get("flagged") is True):
        return NameVerdict.REFUSED_SCORE
    return NameVerdict.ALLOWED
