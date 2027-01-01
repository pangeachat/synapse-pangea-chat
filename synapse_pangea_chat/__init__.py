import ipaddress
import logging
import re
from typing import Any, Dict, Mapping, Optional, Tuple
from urllib.parse import urlparse

from synapse.events import EventBase
from synapse.module_api import ModuleApi
from synapse.types import UserID

from synapse_pangea_chat.activity_session_previews import ActivitySessionPreviews
from synapse_pangea_chat.activity_usage import register_activity_usage
from synapse_pangea_chat.analytics_forward import (
    CONFIG_KEY as ANALYTICS_FORWARD_CONFIG_KEY,
)
from synapse_pangea_chat.analytics_forward import (
    AnalyticsForward,
    parse_analytics_forward_config,
)
from synapse_pangea_chat.assign_room_membership import AssignRoomMembership
from synapse_pangea_chat.blocked_join_gate import BlockedJoinGate
from synapse_pangea_chat.config import (
    DEFAULT_NOTICE_EXTERNAL_LINK_HOSTS,
    PangeaChatConfig,
)
from synapse_pangea_chat.course_default_chats import (
    CourseDefaultChats,
    RecoverCourseDefaultChat,
    SyncCourseDefaultChats,
)
from synapse_pangea_chat.course_member_emails import CourseMemberEmails
from synapse_pangea_chat.course_session_admins import (
    BackfillCourseSessionAdmins,
    CourseSessionAdmins,
)
from synapse_pangea_chat.delayed_push import configure_delayed_push
from synapse_pangea_chat.delayed_push.delayed_push import AUDITED_SYNAPSE_VERSION
from synapse_pangea_chat.delete_room import DeleteRoom
from synapse_pangea_chat.delete_user import DeleteUser
from synapse_pangea_chat.delete_user.only_teacher_leave import OnlyTeacherLeave
from synapse_pangea_chat.direct_message import EnsureDirectMessage
from synapse_pangea_chat.direct_push import DirectPush
from synapse_pangea_chat.discussion_room import (
    DiscussionAdminMirror,
    DiscussionJoinCheck,
    DiscussionRoom,
)
from synapse_pangea_chat.email_invite import InviteByEmail
from synapse_pangea_chat.email_invite.claim_by_email import ClaimByEmail
from synapse_pangea_chat.email_invite.claim_hint import register_claim_hint
from synapse_pangea_chat.email_invite.claimed_course_invitation_api import (
    PATH as CLAIMED_COURSE_INVITATIONS_PATH,
)
from synapse_pangea_chat.email_invite.claimed_course_invitation_api import (
    ClaimedCourseInvitationAPI,
)
from synapse_pangea_chat.email_invite.course_claim_emails import CourseClaimMailer
from synapse_pangea_chat.email_invite.course_claim_notice import CourseClaimNotifier
from synapse_pangea_chat.email_invite.course_claims import CourseClaimStore
from synapse_pangea_chat.email_invite.course_invitation_api import CourseInvitationAPI
from synapse_pangea_chat.email_invite.course_missions import CourseMissionsReader
from synapse_pangea_chat.email_invite.instructor_invitations import (
    InstructorInvitationAPI,
)
from synapse_pangea_chat.email_invite.provision_course import CourseProvisioner
from synapse_pangea_chat.email_invite.student_invitation_api import StudentInvitationAPI
from synapse_pangea_chat.email_invite.teacher_invitations import (
    PATH as TEACHER_INVITATIONS_PATH,
)
from synapse_pangea_chat.email_invite.teacher_invitations import (
    RATE_LIMIT_ROUTE as TEACHER_INVITATIONS_RATE_LIMIT,
)
from synapse_pangea_chat.email_invite.teacher_invitations import (
    TeacherInvitations,
    TeacherInvitationsResource,
)
from synapse_pangea_chat.email_policy import EmailPolicy
from synapse_pangea_chat.export_user_data import ExportUserData
from synapse_pangea_chat.find_user_by_email import FindUserByEmail
from synapse_pangea_chat.grant_instructor_analytics_access import (
    GrantInstructorAnalyticsAccess,
)
from synapse_pangea_chat.limit_user_directory import LimitUserDirectory
from synapse_pangea_chat.lti import register_lti
from synapse_pangea_chat.lti.keys import LtiConfigError, LtiSettings, parse_lti_config
from synapse_pangea_chat.member_analytics_profiles import MemberAnalyticsProfiles
from synapse_pangea_chat.migrate_course_can_dos import (
    MigrateCourseCanDos,
    MigrateCourseProgress,
)
from synapse_pangea_chat.moderation import ChatModeration, tier1_prefilter
from synapse_pangea_chat.moderation import exempt as moderation_exempt
from synapse_pangea_chat.moderation import refusal as moderation_refusal
from synapse_pangea_chat.moderation import severity as moderation_severity
from synapse_pangea_chat.moderation.log_safety import report_failure
from synapse_pangea_chat.name_checks import configure_name_checks
from synapse_pangea_chat.name_checks.hook import (
    AUDITED_SYNAPSE_VERSION as NAME_CHECKS_AUDITED_SYNAPSE_VERSION,
)
from synapse_pangea_chat.name_checks.hook import (
    DEFAULT_NAMES_CHECK_TIMEOUT_SECONDS as NAME_CHECKS_DEFAULT_NAMES_CHECK_TIMEOUT_SECONDS,
)
from synapse_pangea_chat.name_checks.hook import (
    DEFAULT_REQUEST_TIMEOUT_SECONDS as NAME_CHECKS_DEFAULT_TIMEOUT_SECONDS,
)
from synapse_pangea_chat.name_checks.rule import (
    validate_score_limits as validate_name_score_limits,
)
from synapse_pangea_chat.name_checks.signup import SignupNameChecks
from synapse_pangea_chat.name_checks.username_check import PATH as USERNAME_CHECK_PATH
from synapse_pangea_chat.name_checks.username_check import UsernameCheck
from synapse_pangea_chat.notice_delivery import (
    MISSED_MESSAGE_UNSUBSCRIBE_PATH,
    ContactPreferences,
    DeliverNotice,
    MintUnsubscribeLink,
    MissedMessageUnsubscribe,
    NoticeClick,
    NoticeUnsubscribe,
    OpenSessionNotice,
    PrepareNotice,
    ReconcileNotices,
    RefusalStore,
)
from synapse_pangea_chat.notice_delivery.rate_limit import SlidingWindowRateLimiter
from synapse_pangea_chat.preview_with_code import (
    DEFAULT_PREVIEW_WITH_CODE_STATE_EVENT_TYPES,
    PreviewWithCode,
)
from synapse_pangea_chat.public_courses import PublicCourses
from synapse_pangea_chat.public_courses.backfill_l2 import PublicCoursesL2Backfill
from synapse_pangea_chat.quest_courses import register_quest_courses
from synapse_pangea_chat.register_email import RegisterEmailRequestToken
from synapse_pangea_chat.rejoin_as_member import RejoinAsMember
from synapse_pangea_chat.remove_email_pusher import RemoveEmailPusher
from synapse_pangea_chat.room_code import KnockWithCode, RequestRoomCode
from synapse_pangea_chat.room_preview import (
    PANGEA_ACTIVITY_PLAN_STATE_EVENT_TYPE,
    PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE,
    PANGEA_COURSE_MANAGEMENT_STATE_EVENT_TYPE,
    PANGEA_COURSE_MISSIONS_STATE_EVENT_TYPE,
    PANGEA_COURSE_PLAN_STATE_EVENT_TYPE,
    PANGEA_TEACHER_MODE_STATE_EVENT_TYPE,
    RoomPreview,
    invalidate_room_cache,
)
from synapse_pangea_chat.safety_incidents import register_safety_incidents
from synapse_pangea_chat.scheduled_announcements import (
    register_scheduled_announcements,
)
from synapse_pangea_chat.set_course_plan import SetCoursePlan
from synapse_pangea_chat.stale_progress_guard import register_stale_progress_guard
from synapse_pangea_chat.student_invitations import register_student_invitations
from synapse_pangea_chat.student_invitations.rate_limits import (
    limit_for,
    parse_rate_limits,
)
from synapse_pangea_chat.student_invitations.rooms import (
    ModuleCourseAdmins,
    ModuleCourseRooms,
)
from synapse_pangea_chat.support_bot import SupportBot
from synapse_pangea_chat.unread_counts import UnreadCounts
from synapse_pangea_chat.user_activity import (
    CourseActivities,
    UserActivity,
    UserActivityCache,
    UserActivityRefresh,
    UserCourses,
)
from synapse_pangea_chat.user_directory_search import UserDirectorySearch

logger = logging.getLogger("synapse.modules.synapse_pangea_chat")

_SUPPORT_BOT_CONFIG_KEYS = frozenset(
    {
        "user_id",
        "team_user_id",
        "email",
        "daily_reply_limit",
        "daily_message_limit",
        "suggestion_gap_minutes",
    }
)

# Every key the `moderation` config block accepts. The retired regex key is in
# the set on purpose: it has its own migration error, which says what to write
# instead, and that is a better answer than "unknown key".
_MODERATION_CONFIG_KEYS = frozenset(
    {
        "tier1_enabled",
        "tier1_phone_regions",
        "tier2_enabled",
        "choreo_base_url",
        "choreo_access_token",
        "redaction_reason_prefix",
        "tier2_moderate_activity_rooms",
        "tier2_workers",
        "tier2_queue_size",
        "tier2_max_batch",
        "tier2_max_batch_chars",
        "tier2_batch_max_wait_seconds",
        "tier2_request_timeout_seconds",
        "tier2_breaker_failure_threshold",
        "tier2_breaker_cooldown_seconds",
        "tier2_breaker_max_cooldown_seconds",
        "tier2_drain_timeout_seconds",
        "tier2_supervisor_interval_seconds",
        moderation_exempt.CONFIG_KEY,
        moderation_exempt.LEGACY_CONFIG_KEY,
        moderation_refusal.CONFIG_KEY,
        moderation_severity.CONFIG_KEY,
    }
)


def _moderation_int(
    moderation: Dict[str, Any], key: str, low: int, high: int, default: int
) -> int:
    value = moderation.get(key, default)
    # `bool` before `int`, because `True` IS an `int` in Python and
    # `tier2_workers: true` would otherwise configure a pool of one.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'Config "moderation.{key}" must be an integer')
    if not low <= value <= high:
        raise ValueError(f'Config "moderation.{key}" must be between {low} and {high}')
    return value


def _moderation_float(
    moderation: Dict[str, Any], key: str, low: float, high: float, default: float
) -> float:
    value = moderation.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'Config "moderation.{key}" must be a number')
    if not low <= float(value) <= high:
        raise ValueError(f'Config "moderation.{key}" must be between {low} and {high}')
    return float(value)


_CHOREO_URL_SCHEMES = ("http", "https")
# What a DNS label may contain, and how long it may be. Checked because
# twisted marks a structurally invalid hostname bad and fails the connection
# before it ever resolves - so an empty interior label, a semicolon, or an
# over-long label is another value that starts cleanly and moderates nothing.
_DNS_LABEL = re.compile(r"^[A-Za-z0-9_-]{1,63}$")


def _validate_choreo_host(hostname: Optional[str], netloc: str) -> None:
    if hostname is None:
        return
    if netloc.startswith("[") or ":" in hostname:
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            raise ValueError(
                'Config "moderation.choreo_base_url" has brackets around '
                "something that is not an IP address"
            ) from None
        return
    try:
        ipaddress.ip_address(hostname)
    # silent-ok: not an IP literal; validated as a hostname below
    except ValueError:
        pass
    else:
        return
    for label in hostname.rstrip(".").split("."):
        if not _DNS_LABEL.match(label):
            raise ValueError(
                'Config "moderation.choreo_base_url" host is not a usable '
                f"name: the label {label!r} is empty, too long, or contains a "
                "character a hostname cannot contain"
            )


def _discussion_choreo_base_url(value: Any) -> Optional[str]:
    """``discussion_room_choreo_base_url`` as a base URL the activity read's
    path can be appended to, or None when unset."""
    if value is None:
        return None
    name = 'Config "discussion_room_choreo_base_url"'
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string when set")
    raw = value.strip()
    parsed = urlparse(raw)
    if parsed.scheme not in _CHOREO_URL_SCHEMES or not parsed.hostname:
        raise ValueError(f"{name} must be an http or https URL with a host")
    if "?" in raw or "#" in raw or "@" in parsed.netloc:
        raise ValueError(
            f"{name} must be a base URL with no query, fragment or credentials"
        )
    return raw.rstrip("/")


def _validate_choreo_base_url(value: str) -> str:
    """Return the usable form of `value`, or raise saying why there is none.

    The checks are on the RAW string as well as on the parse, because the parse
    alone accepts values the request builder then mangles. The endpoint path is
    appended with `f"{base_url.rstrip('/')}/choreo/moderate"`, so a trailing `?`
    or `#` - which `urlparse` reports as an empty query and an empty fragment,
    both falsy - turns the path into `?/choreo/moderate` or swallows it into a
    fragment, and every request goes to `/`. Whitespace, control characters and
    non-ASCII fail later still, inside twisted's URI parsing, where the failure
    is one more swallowed exception per message and no error anybody sees.

    The stripped value is RETURNED rather than validated in place: validating a
    stripped copy and then storing the original is how `"https://host "` passed
    a check it did not satisfy.
    """
    raw = value.strip()
    for character, description in (("?", "a query string"), ("#", "a fragment")):
        if character in raw:
            raise ValueError(
                'Config "moderation.choreo_base_url" must not contain '
                f"{description}; the request path is appended to it, so "
                f"{character!r} would send every moderation check to a "
                "different path than the one configured"
            )
    if not raw.isascii():
        raise ValueError(
            'Config "moderation.choreo_base_url" must be ASCII. An '
            "internationalised host has to be given in its punycode form "
            '("xn--..."), because the request URI is built as bytes'
        )
    # Every space, tab, carriage return, newline and control character, not a
    # hand-written list of the ones somebody thought of: `"host\r/a"` was
    # rejected by twisted and accepted here because `\r` was not on the list.
    if any(
        character.isspace() or ord(character) < 0x21 or ord(character) == 0x7F
        for character in raw
    ):
        raise ValueError(
            'Config "moderation.choreo_base_url" must not contain whitespace '
            "or control characters; twisted refuses to build a request URI "
            "from one, on every message"
        )
    parsed = urlparse(raw)
    if parsed.scheme not in _CHOREO_URL_SCHEMES:
        raise ValueError(
            'Config "moderation.choreo_base_url" must be an http or https URL; '
            f"got scheme {parsed.scheme!r}. Every moderation check would fail "
            "against any other scheme, and each failure is swallowed by the "
            "fail-open handler, so the effect is unmoderated messages and no "
            "error."
        )
    if "@" in parsed.netloc:
        # Includes the empty-userinfo case `https://@host`, which `username`
        # and `password` both report as falsy while twisted reads the whole
        # `@host` as the hostname.
        raise ValueError(
            'Config "moderation.choreo_base_url" must not carry credentials or '
            "an empty userinfo marker; use moderation.choreo_access_token. A "
            "URL is logged and reported in far more places than a token is."
        )
    if not parsed.hostname:
        # `netloc` is not the test: `"https://:443"` has a non-empty netloc and
        # no host at all.
        raise ValueError(
            'Config "moderation.choreo_base_url" must include a host, as in '
            '"https://choreo.example.org"'
        )
    try:
        port = parsed.port
    except ValueError:
        # `urlparse` raises here for a non-numeric or out-of-range port, and
        # only when the attribute is read - which nothing did, so
        # `"https://host:99999"` and `"https://host:bad"` both started cleanly.
        raise ValueError(
            'Config "moderation.choreo_base_url" has a port that is not a '
            "number between 1 and 65535"
        ) from None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(
            'Config "moderation.choreo_base_url" has a port outside 1-65535'
        )
    if parsed.netloc.endswith(":"):
        # `urlparse` reports no port for a bare trailing colon, so the range
        # check above never sees it - and twisted keeps the colon as part of
        # the hostname, which then fails to resolve on every request. Tested on
        # `netloc`, not on a bracket-stripped copy: `https://[::1]` legitimately
        # ends in a colon inside the brackets, and stripping them made a valid
        # IPv6 base URL look like a dangling port separator.
        raise ValueError(
            'Config "moderation.choreo_base_url" ends its host with a colon '
            "and no port"
        )
    _validate_choreo_host(parsed.hostname, parsed.netloc)
    if parsed.params:
        raise ValueError(
            'Config "moderation.choreo_base_url" must be a base URL with no '
            "path parameters; the request path is appended to it"
        )
    if parsed.scheme != "https":
        # Not an error: a local stack and the E2E suite legitimately run over
        # plaintext. Naming it is what keeps it a deliberate choice.
        logger.warning(
            'Config "moderation.choreo_base_url" is not https, so the '
            "moderation service account's bearer token and every moderated "
            "message cross the network in the clear"
        )
    return raw


#: Every key the `name_checks` block accepts.
_NAME_CHECKS_KEYS = frozenset(
    {
        "enabled",
        "require_synapse_version",
        "refuse_on_full_word_list",
        "record_self_harm_incidents",
        "score_limits",
        "request_timeout_seconds",
        "names_check_timeout_seconds",
    }
)


def _positive_seconds(block: dict, block_name: str, key: str, default: float) -> float:
    """A positive number of seconds from a config block, or raise."""
    value = block.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f'Config "{block_name}.{key}" must be a positive number')
    return float(value)


class PangeaChat:
    """
    Unified Pangea Chat module for Synapse.

    Composes all previously separate synapse modules:
    - PublicCourses: public course listing endpoint
    - RoomPreview: room state preview endpoint
    - KnockWithCode / RequestRoomCode: room code invitation endpoints
    - DeleteRoom: room deletion endpoint
    - LimitUserDirectory: user directory spam filtering
    """

    def __init__(self, config: PangeaChatConfig, api: ModuleApi):
        self._api = api
        self._config = config

        # --- Delayed Push ---
        configure_delayed_push(config)

        # --- Name checks ---
        self.name_checker = configure_name_checks(config, api)
        if self.name_checker is not None:
            SignupNameChecks(api, self.name_checker).register()
            # The Google sign-up username page's live check (only with checks on).
            self._api.register_web_resource(
                path=USERNAME_CHECK_PATH,
                resource=UsernameCheck(api, self.name_checker),
            )

        # --- Public Courses ---
        self.public_courses = PublicCourses(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/public_courses",
            resource=self.public_courses,
        )
        self._api.register_web_resource(
            path="/_synapse/client/unstable/org.pangea/public_courses",
            resource=self.public_courses,
        )

        # --- Public Courses l2 backfill (one-time, operator-gated) ---
        # Off unless the operator sets public_courses_backfill_l2. Constructing
        # it is what arms it, so when the flag is false nothing is scheduled.
        self.public_courses_l2_backfill: Optional[PublicCoursesL2Backfill] = None
        if config.public_courses_backfill_l2:
            self.public_courses_l2_backfill = PublicCoursesL2Backfill(api, config)
            self.public_courses_l2_backfill.schedule()

        # --- Room Preview ---
        self.room_preview_resource = RoomPreview(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/unstable/org.pangea/room_preview",
            resource=self.room_preview_resource,
        )

        # Register reactive cache invalidation callback for room preview
        self._api.register_third_party_rules_callbacks(
            on_new_event=self._on_new_event_room_preview,
        )

        # --- Discussion rooms ---
        # Places a student in a room for one of their course's discussions and
        # ends or reopens their seat; the server is the only writer of seats.
        # The join check and the admin mirror need the discussion bot
        # (discussion-room.instructions.md).
        self.discussion_room_resource = DiscussionRoom(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/discussion_room",
            resource=self.discussion_room_resource,
        )
        # The discussion bot is user_activity_notification_bot_user_id, shared
        # with the user-activity filter.
        if config.user_activity_notification_bot_user_id:
            self.discussion_join_check = DiscussionJoinCheck(
                api, config.user_activity_notification_bot_user_id
            )
            self.discussion_admin_mirror = DiscussionAdminMirror(
                api, config.user_activity_notification_bot_user_id
            )

        # --- Activity Session Previews ---
        # Space-scoped session discovery: a thin front on the room_preview
        # reader (shares its cache, invalidation, and rate limiter).
        self.activity_session_previews_resource = ActivitySessionPreviews(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/activity_session_previews",
            resource=self.activity_session_previews_resource,
        )

        # --- Requested-course claim (shared by Room Code and Create Course Space) ---
        # One store and one mailer: the v2 preparation records the requesting
        # address and sends the claim link; knock_with_code takes the claim and
        # sends the class link (knock-with-code.instructions.md).
        course_claim_store = CourseClaimStore(api._hs)
        course_claim_mailer = CourseClaimMailer(
            api, postal_address=config.notice_email_postal_address or ""
        )
        course_claim_notifier = CourseClaimNotifier(
            api, config, course_claim_store, course_claim_mailer
        )
        course_claim_notifier.start_retry_loop()
        provisioner = CourseProvisioner(
            api,
            course_claim_store.invitations,
            course_claim_store,
            course_claim_notifier,
            course_missions=CourseMissionsReader(
                api, config.cms_base_url, config.cms_service_api_key
            ),
            blocked_join_gate_enabled=config.blocked_join_gate_enabled,
        )
        # --- Student invitations (seats): routes, claim, leave release ---
        # `…/student_invitations` itself is the course invite code read
        # (email_invite.student_invitation_api); the seat routes sit under it,
        # and one resource serves the path, handing that read to it.
        self.student_invitations = register_student_invitations(
            api, config, base=StudentInvitationAPI(api, course_claim_store)
        )
        # Browse refuses a managed student while joining other courses is off.
        self.public_courses.browse_refusal = (
            self.student_invitations.controls.browse_refusal
        )

        # Registers its own sign-in and verified-address callbacks.
        self.claim_by_email = ClaimByEmail(
            api,
            course_claim_store.invitations,
            provisioner,
            student_claims=self.student_invitations.claims,
        )
        # Set Course Plan's room rewrite, shared with the invitation-side
        # replacement of a claimed course (registered under its own path below).
        self.set_course_plan_resource = SetCoursePlan(api, config)
        for endpoint, mode in (
            ("create_course_space", "prepare"),
            ("send_course_claim_reminder", "reminder"),
            ("course_invitations", "status"),
        ):
            api.register_web_resource(
                path="/_synapse/client/pangea/v2/" + endpoint,
                resource=CourseInvitationAPI(
                    api,
                    config,
                    course_claim_store,
                    course_claim_store.invitations,
                    course_claim_mailer,
                    mode,
                    room_plan=self.set_course_plan_resource,
                ),
            )
        # Additional-instructor invitations into an existing course: prepared
        # here, emailed by the caller through the v2 reminder endpoint, and
        # claimed through the same code path as a first claim.
        api.register_web_resource(
            path="/_synapse/client/pangea/v2/instructor_invitations",
            resource=InstructorInvitationAPI(
                api, config, course_claim_store, course_claim_store.invitations
            ),
        )
        # A course admin's own teacher invitations (the dashboard's Add teachers):
        # the same invitation, emailed by this module now or at the teacher's time.
        teacher_invitations = TeacherInvitations(
            api,
            course_claim_store.invitations,
            course_claim_store,
            CourseInvitationAPI(
                api,
                config,
                course_claim_store,
                course_claim_store.invitations,
                course_claim_mailer,
                "reminder",
            ),
            ModuleCourseAdmins(api),
            ModuleCourseRooms(api),
        )
        burst, seconds = limit_for(
            config.student_invitation_rate_limits, TEACHER_INVITATIONS_RATE_LIMIT
        )
        api.register_web_resource(
            path=TEACHER_INVITATIONS_PATH,
            resource=TeacherInvitationsResource(
                api,
                teacher_invitations,
                SlidingWindowRateLimiter(
                    requests_per_burst=burst, burst_duration_seconds=seconds
                ),
            ),
        )
        teacher_invitations.start()

        # --- Room Code ---

        self.knock_with_code_resource = KnockWithCode(
            api, config, course_claim_store, course_claim_notifier, provisioner
        )
        self.request_code_resource = RequestRoomCode(api, config, course_claim_store)
        api.register_web_resource(
            path="/_synapse/client/pangea/v1/knock_with_code",
            resource=self.knock_with_code_resource,
        )
        api.register_web_resource(
            path="/_synapse/client/pangea/v1/request_room_code",
            resource=self.request_code_resource,
        )

        # --- Preview With Code ---
        self.preview_with_code_resource = PreviewWithCode(
            api, config, course_claim_store, provisioner
        )
        api.register_web_resource(
            path="/_synapse/client/pangea/v1/preview_with_code",
            resource=self.preview_with_code_resource,
        )

        # --- Invite By Email ---
        self.invite_by_email_resource = InviteByEmail(api, config, course_claim_store)
        api.register_web_resource(
            path="/_synapse/client/pangea/v1/invite_by_email",
            resource=self.invite_by_email_resource,
        )
        # The course invitations the caller claimed (the choreographer's
        # promised-gift check reads it with the caller's own token).
        api.register_web_resource(
            path=CLAIMED_COURSE_INVITATIONS_PATH,
            resource=ClaimedCourseInvitationAPI(api, course_claim_store.invitations),
        )
        # What the app shows a signed-out educator who opened a claim link.
        register_claim_hint(api, config, course_claim_store.invitations)
        # Which invitations a course's students joined through (the dashboard
        # and the runner read it): served at `…/student_invitations` through
        # register_student_invitations above, which shares that path.

        # --- Delete Room ---
        self.delete_room_resource = DeleteRoom(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/delete_room",
            resource=self.delete_room_resource,
        )

        # --- Delete User ---
        self.delete_user_resource = DeleteUser(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/delete_user",
            resource=self.delete_user_resource,
        )
        # The only teacher of a course may not leave it, as she may not delete
        # her account (#466).
        self.only_teacher_leave = OnlyTeacherLeave(api)
        # A role does not survive leaving a course: whoever comes back is
        # lowered to what the join grants (rejoin_as_member). Once, on the
        # main process, which sees every event: those it persists, and the
        # rest through replication.
        if api.worker_name is None:
            self.rejoin_as_member = RejoinAsMember(api)

        # --- Scheduled Announcements ---
        # A person's waiting announcements are part of their data export.
        scheduled_announcements = register_scheduled_announcements(api, config)

        # --- Export User Data ---
        self.export_user_data_resource = ExportUserData(
            api, config, scheduled_announcements
        )
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/export_user_data",
            resource=self.export_user_data_resource,
        )

        # --- Find User By Email ---
        self.find_user_by_email_resource = FindUserByEmail(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/find_user_by_email",
            resource=self.find_user_by_email_resource,
        )

        # --- Remove Email Pusher ---
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/remove_email_pusher",
            resource=RemoveEmailPusher(api, config),
        )

        # --- Set Course Plan ---
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/set_course_plan",
            resource=self.set_course_plan_resource,
        )

        # --- Migrate Course Can-Dos ---
        # One-off: old Can-Do ids to merged ones in a course space
        # (design: migrate_course_can_dos/migrate_course_can_dos.py's docstring).
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/migrate_course_can_dos",
            resource=MigrateCourseCanDos(api),
        )
        # Then each learner's progress record, sent as the learner
        # (design: migrate_course_can_dos/course_progress.py's docstring).
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/migrate_course_progress",
            resource=MigrateCourseProgress(api),
        )

        # --- Quest Courses ---
        # Which course spaces and unclaimed courses use each quest, read by
        # the CMS content review (quest-courses.instructions.md).
        self.quest_courses = register_quest_courses(api, config, course_claim_store)

        # --- Activity Usage ---
        # Whether any session names an activity, and each activity's play and
        # completion totals, read by the CMS (activity-usage.instructions.md).
        self.activity_usage = register_activity_usage(api)

        # --- Course Member Emails ---
        # Registered only when enabled, so the path does not exist otherwise.
        if config.course_member_emails_enabled:
            self.course_member_emails_resource = CourseMemberEmails(api, config)
            self._api.register_web_resource(
                path="/_synapse/client/pangea/v1/course_member_emails",
                resource=self.course_member_emails_resource,
            )

        # --- Analytics forward (dashboard inputs pushed to admin-dash-api) ---
        # Constructed only when configured (ingest URL + shared secret):
        # construction registers its callbacks and endpoints. The loop itself
        # runs only on the background-tasks instance, never in the send path.
        self.analytics_forward: Optional[AnalyticsForward] = None
        if config.analytics_forward is not None:
            self.analytics_forward = AnalyticsForward(
                api,
                config.analytics_forward,
                self.student_invitations.course_share,
                # The bot that creates discussion rooms, as DiscussionRoom has it.
                config.user_activity_notification_bot_user_id,
            )
        else:
            logger.info(
                "analytics_forward is not configured; the dashboard's Matrix "
                "inputs are not forwarded"
            )
            if config.moderation_tier1_enabled or config.moderation_tier2_enabled:
                # Incidents are recorded but nothing carries them to the
                # Safety page, which reads only the dashboard's copy.
                report_failure(
                    "safety.forward.unconfigured",
                    "moderation is on but analytics_forward is not configured; "
                    "no incident reaches the Safety page",
                    level="warning",
                )

        # --- Member Analytics Profiles ---
        self.member_analytics_profiles_resource = MemberAnalyticsProfiles(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/member_analytics_profiles",
            resource=self.member_analytics_profiles_resource,
        )

        # --- Unread Counts ---
        self.unread_counts_resource = UnreadCounts(api)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/unread_counts",
            resource=self.unread_counts_resource,
        )

        # --- Safety page: reports and the incident read ---
        # Always registered: a report is recorded whether or not moderation is
        # on, and the read is how a course admin sees both. A report about a
        # managed student also reaches their Protected courses.
        register_safety_incidents(
            api,
            config,
            managing_courses=self.student_invitations.controls.protected_courses,
        )

        # --- User Activity ---
        # The route reads a table the module keeps (user-activity.instructions.md, "DB query strategy"):
        # brought up to date on a loop, on demand through the refresh route, and in full when asked.
        self.user_activity_cache = UserActivityCache(
            api._hs.get_datastores().main.db_pool
        )
        self.user_activity_resource = UserActivity(
            api, config, self.user_activity_cache
        )
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/user_activity",
            resource=self.user_activity_resource,
        )
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/user_activity_refresh",
            resource=UserActivityRefresh(api, config, self.user_activity_cache),
        )
        if (
            config.user_activity_refresh_interval_seconds > 0
            and self._api.should_run_background_tasks()
        ):
            # The first refresh soon after start (a rebuild when the table is new), then the loop: on the
            # one instance that runs background tasks and never on the other workers. The looping call
            # already keeps to that instance; the delayed first call did not, and on 2026-10-21 every
            # process of a 17-process deployment rebuilt the table at once at each restart, colliding on
            # the watermarks (user-activity doc, "DB query strategy").
            self._api.delayed_background_call(
                15_000,
                self._refresh_user_activity,
                desc="pangea_user_activity_first_refresh",
            )
            self._api.looping_background_call(
                self._refresh_user_activity,
                config.user_activity_refresh_interval_seconds * 1000,
                desc="pangea_user_activity_refresh",
            )

        # --- Course Activities ---
        self.course_activities_resource = CourseActivities(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/course_activities",
            resource=self.course_activities_resource,
        )

        # --- User Courses ---
        self.user_courses_resource = UserCourses(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/user_courses",
            resource=self.user_courses_resource,
        )

        # --- Register Email ---
        self.register_email_resource = RegisterEmailRequestToken(
            api, config, name_checker=self.name_checker
        )
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/register/email/requestToken",
            resource=self.register_email_resource,
        )

        # --- Email Address Policy ---
        # Homeserver-wide, so Synapse's own registration endpoint is covered
        # too, not only the Pangea route registered above.
        self.email_policy: Optional[EmailPolicy] = None
        if config.email_policy_enabled:
            self.email_policy = EmailPolicy(config, api)

        # --- Assign Room Membership ---
        self.assign_room_membership_resource = AssignRoomMembership(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/assign_room_membership",
            resource=self.assign_room_membership_resource,
        )

        # --- Grant Instructor Analytics Access ---
        self.grant_instructor_analytics_access_resource = (
            GrantInstructorAnalyticsAccess(
                api, config, self.student_invitations.course_share
            )
        )
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/grant_instructor_analytics_access",
            resource=self.grant_instructor_analytics_access_resource,
        )

        # --- Direct Message ---
        self.ensure_direct_message_resource = EnsureDirectMessage(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/ensure_direct_message",
            resource=self.ensure_direct_message_resource,
        )

        # --- Support bot ---
        # Answers a user's direct chat with the Support account.
        self.support_bot: Optional[SupportBot] = None
        if config.support_bot_user_id is not None:
            self.support_bot = SupportBot(
                api,
                config,
                self.ensure_direct_message_resource._ensure_direct_entry,
            )

        # --- Blocked Join Gate ---
        if config.blocked_join_gate_enabled:
            self.blocked_join_gate = BlockedJoinGate(config, api)

        # --- Course Default Chats ---
        # Registered only when enabled, so the hook does not fire and the
        # repair path does not exist otherwise.
        if config.course_default_chats_enabled:
            self.course_default_chats = CourseDefaultChats(api)
            self._api.register_web_resource(
                path="/_synapse/client/pangea/v1/sync_course_default_chats",
                resource=SyncCourseDefaultChats(api, self.course_default_chats),
            )
            self._api.register_web_resource(
                path="/_synapse/client/pangea/v1/recover_course_default_chat",
                resource=RecoverCourseDefaultChat(api, self.course_default_chats),
            )

        # --- Course Session Admins ---
        # Joins a course's admins to each new activity session linked into the
        # course, hidden and muted in their app.
        if config.course_session_admins_enabled:
            # Discussion rooms keep their own power levels (the bot alone
            # invites), so their admins are joined but never raised.
            self.course_session_admins = CourseSessionAdmins(
                api,
                discussion_bot_user_id=(
                    config.user_activity_notification_bot_user_id or None
                ),
            )
            self._api.register_web_resource(
                path="/_synapse/client/pangea/v1/backfill_course_session_admins",
                resource=BackfillCourseSessionAdmins(api, self.course_session_admins),
            )

        # --- Direct Push ---
        self.direct_push_resource = DirectPush(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/send_push",
            resource=self.direct_push_resource,
        )

        # --- Notice Delivery ---
        self.prepare_notice_resource = PrepareNotice(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/prepare_notice",
            resource=self.prepare_notice_resource,
        )
        self.deliver_notice_resource = DeliverNotice(
            api, config, self.direct_push_resource
        )
        self.deliver_notice_resource.schedule.start()
        if config.open_session_notice_bot_user_id is not None:
            self.open_session_notice = OpenSessionNotice(
                api,
                self.deliver_notice_resource,
                config.open_session_notice_bot_user_id,
            )
            self._api.register_third_party_rules_callbacks(
                on_new_event=self.open_session_notice.on_new_event,
            )
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/deliver_notice",
            resource=self.deliver_notice_resource,
        )
        # Server admins finish the records scheduled notices left unfinished.
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/reconcile_notices",
            resource=ReconcileNotices(
                api, config, self.deliver_notice_resource.schedule
            ),
        )
        self.notice_refusal_store = RefusalStore(api)
        self.notice_unsubscribe_resource = NoticeUnsubscribe(
            api, config, self.notice_refusal_store
        )
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/unsubscribe",
            resource=self.notice_unsubscribe_resource,
        )
        # What the signed-in person refused as a CMS contact, for the app's
        # email preferences, beside the account's own switches.
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/contact_preferences",
            resource=ContactPreferences(api, config),
        )
        # The same signed link, minted for account mail the engagement runner sends itself.
        self.notice_unsubscribe_link_resource = MintUnsubscribeLink(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/notice_unsubscribe_link",
            resource=self.notice_unsubscribe_link_resource,
        )
        if config.notice_missed_message_unsubscribe_enabled:
            # Module resources are attached after Synapse's own, so this
            # replaces Synapse's page at the path its missed-message email
            # links to, in the body and in the List-Unsubscribe header.
            self._api.register_web_resource(
                path=MISSED_MESSAGE_UNSUBSCRIBE_PATH,
                resource=MissedMessageUnsubscribe(
                    api, config, self.notice_refusal_store
                ),
            )
        self.notice_click_resource = NoticeClick(api, config)
        self._api.register_web_resource(
            path="/_synapse/client/pangea/v1/n",
            resource=self.notice_click_resource,
        )

        # --- Server-side chat moderation ---
        # Constructed only when a tier is enabled: construction is what
        # registers the callbacks, so dark config stays truly dark.
        self.chat_moderation: Optional[ChatModeration] = None
        if config.moderation_tier1_enabled or config.moderation_tier2_enabled:
            self.chat_moderation = ChatModeration(api, config)
            # A managed student's flags also reach their Protected courses.
            self.chat_moderation.route_to_managing_courses(
                self.student_invitations.controls.protected_courses
            )

        # --- Limit User Directory ---
        if config.limit_user_directory_public_attribute_search_path is not None:
            # TODO(phase-out): Remove LimitUserDirectory spam-checker callback after
            # all clients are migrated to /_synapse/client/pangea/v1/user_directory/search.
            # Keeping both paths temporarily preserves backwards compatibility.
            self.limit_user_directory = LimitUserDirectory(
                config, api, is_managed=self.student_invitations.controls.is_managed
            )

        # --- User Directory Search ---
        if config.limit_user_directory_public_attribute_search_path is not None:
            # TODO(phase-out): Once migration is complete, make this endpoint the
            # only supported directory search path and delete legacy callback wiring.
            self.user_directory_search_resource = UserDirectorySearch(
                api, config, ensure_managed_table=self.student_invitations.store.ensure
            )
            self._api.register_web_resource(
                path="/_synapse/client/pangea/v1/user_directory/search",
                resource=self.user_directory_search_resource,
            )

        # --- LTI 1.3 tool core (Canvas) ---
        # Registered only with a usable private key in config; otherwise the
        # paths do not exist and the reason is logged.
        self.lti_store = register_lti(api, config, self.student_invitations)

        # --- Stale course progress guard ---
        # Last of the check_event_allowed callbacks: Synapse stops at the first
        # one that replaces an event (stale_progress_guard/guard.py).
        self.stale_progress_guard = register_stale_progress_guard(api)

    async def _on_new_event_room_preview(
        self,
        event: EventBase,
        _: Mapping[Tuple[str, str], EventBase],
    ) -> None:
        """
        Handle new events to reactively invalidate room preview cache
        when relevant state events change.
        """
        if not event.is_state():
            return

        if event.type not in self._config.set_room_preview_state_event_types:
            return

        room_id = event.room_id
        invalidate_room_cache(room_id)

    async def _refresh_user_activity(self) -> None:
        """One turn of the kept activity table's refresh (``UserActivityCache.refresh``)."""
        try:
            await self.user_activity_cache.refresh()
        except (
            Exception
        ):  # noqa: BLE001  # silent-ok: logged with its traceback; the loop's next turn tries again, and the route's activity_refreshed_at shows the table's age
            logger.exception("user activity refresh failed")

    @staticmethod
    def parse_config(config: Dict[str, Any]) -> PangeaChatConfig:
        config = dict(config)

        # --- public_courses config ---
        public_courses_burst_duration_seconds = config.get(
            "public_courses_burst_duration_seconds", 120
        )
        if public_courses_burst_duration_seconds < 1:
            raise ValueError("public_courses_burst_duration_seconds must be >= 1")

        public_courses_requests_per_burst = config.get(
            "public_courses_requests_per_burst", 120
        )
        if public_courses_requests_per_burst < 1:
            raise ValueError("public_courses_requests_per_burst must be >= 1")

        course_plan_state_event_type = config.get("course_plan_state_event_type", None)

        public_courses_backfill_l2 = config.get("public_courses_backfill_l2", False)
        if not isinstance(public_courses_backfill_l2, bool):
            raise ValueError('Config "public_courses_backfill_l2" must be a boolean')

        public_courses_cms_cache_ttl_seconds = config.get(
            "public_courses_cms_cache_ttl_seconds", 5
        )
        if (
            not isinstance(public_courses_cms_cache_ttl_seconds, int)
            or public_courses_cms_cache_ttl_seconds < 1
        ):
            raise ValueError(
                "public_courses_cms_cache_ttl_seconds must be an integer >= 1"
            )

        # --- room_preview config ---
        room_preview_state_event_types = config.get(
            "room_preview_state_event_types", ["p.room_summary"]
        )
        if not isinstance(room_preview_state_event_types, list):
            room_preview_state_event_types = ["p.room_summary"]

        # Always include PANGEA state event types
        pangea_types = [
            PANGEA_COURSE_PLAN_STATE_EVENT_TYPE,
            PANGEA_ACTIVITY_PLAN_STATE_EVENT_TYPE,
            PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE,
            PANGEA_COURSE_MANAGEMENT_STATE_EVENT_TYPE,
            PANGEA_COURSE_MISSIONS_STATE_EVENT_TYPE,
            PANGEA_TEACHER_MODE_STATE_EVENT_TYPE,
        ]
        all_event_types = list(set(room_preview_state_event_types + pangea_types))

        room_preview_burst_duration_seconds = config.get(
            "room_preview_burst_duration_seconds", 60
        )
        room_preview_requests_per_burst = config.get(
            "room_preview_requests_per_burst", 10
        )

        # --- discussion_room config ---
        # Request limits are in the shared table (student_invitations/rate_limits.py).
        discussion_room_capacity = config.get("discussion_room_capacity", 4)
        if (
            not isinstance(discussion_room_capacity, int)
            or isinstance(discussion_room_capacity, bool)
            or discussion_room_capacity < 1
        ):
            raise ValueError(
                'Config "discussion_room_capacity" must be an integer >= 1'
            )
        discussion_room_choreo_base_url = _discussion_choreo_base_url(
            config.get("discussion_room_choreo_base_url", None)
        )

        # --- room_code config ---
        knock_with_code_requests_per_burst = config.get(
            "knock_with_code_requests_per_burst", 10
        )
        knock_with_code_burst_duration_seconds = config.get(
            "knock_with_code_burst_duration_seconds", 60
        )
        course_claim_response_hold_seconds = config.get(
            "course_claim_response_hold_seconds", 5.0
        )
        if (
            isinstance(course_claim_response_hold_seconds, bool)
            or not isinstance(course_claim_response_hold_seconds, (int, float))
            or not 0 <= course_claim_response_hold_seconds <= 15
        ):
            raise ValueError(
                "course_claim_response_hold_seconds must be a number from 0 to 15"
            )

        # --- preview_with_code config ---
        preview_with_code_requests_per_burst = config.get(
            "preview_with_code_requests_per_burst", 5
        )
        if (
            not isinstance(preview_with_code_requests_per_burst, int)
            or preview_with_code_requests_per_burst < 1
        ):
            raise ValueError(
                "preview_with_code_requests_per_burst must be an integer >= 1"
            )
        preview_with_code_burst_duration_seconds = config.get(
            "preview_with_code_burst_duration_seconds", 60
        )
        if (
            not isinstance(preview_with_code_burst_duration_seconds, int)
            or preview_with_code_burst_duration_seconds < 1
        ):
            raise ValueError(
                "preview_with_code_burst_duration_seconds must be an integer >= 1"
            )
        preview_with_code_state_event_types = config.get(
            "preview_with_code_state_event_types",
            list(DEFAULT_PREVIEW_WITH_CODE_STATE_EVENT_TYPES),
        )
        if not isinstance(preview_with_code_state_event_types, list) or not all(
            isinstance(t, str) for t in preview_with_code_state_event_types
        ):
            raise ValueError(
                "preview_with_code_state_event_types must be a list of strings"
            )

        # --- delete_room config ---
        delete_room_requests_per_burst = config.get(
            "delete_room_requests_per_burst", 10
        )
        delete_room_burst_duration_seconds = config.get(
            "delete_room_burst_duration_seconds", 60
        )
        delete_room_purge_delay_seconds = config.get(
            "delete_room_purge_delay_seconds", 604800
        )

        # --- user_activity config ---
        user_activity_requests_per_burst = config.get(
            "user_activity_requests_per_burst", 10
        )
        user_activity_burst_duration_seconds = config.get(
            "user_activity_burst_duration_seconds", 60
        )
        user_activity_notification_bot_user_id = config.get(
            "user_activity_notification_bot_user_id"
        )
        if user_activity_notification_bot_user_id is not None:
            if not isinstance(user_activity_notification_bot_user_id, str):
                raise ValueError(
                    'Config "user_activity_notification_bot_user_id" must be a string'
                )
            if not user_activity_notification_bot_user_id.strip():
                raise ValueError(
                    'Config "user_activity_notification_bot_user_id" must not be empty'
                )
        user_activity_refresh_interval_seconds = config.get(
            "user_activity_refresh_interval_seconds", 300
        )
        if (
            isinstance(user_activity_refresh_interval_seconds, bool)
            or not isinstance(user_activity_refresh_interval_seconds, int)
            or user_activity_refresh_interval_seconds < 0
        ):
            raise ValueError(
                'Config "user_activity_refresh_interval_seconds" must be an integer >= 0 (0 turns the loop off)'
            )
        user_activity_refresh_on_read = config.get(
            "user_activity_refresh_on_read", False
        )
        if not isinstance(user_activity_refresh_on_read, bool):
            raise ValueError('Config "user_activity_refresh_on_read" must be a boolean')

        # --- delete_user config ---
        delete_user_requests_per_burst = config.get("delete_user_requests_per_burst", 5)
        delete_user_burst_duration_seconds = config.get(
            "delete_user_burst_duration_seconds", 60
        )
        delete_user_schedule_delay_seconds = config.get(
            "delete_user_schedule_delay_seconds", 7 * 24 * 60 * 60
        )
        delete_user_processor_interval_seconds = config.get(
            "delete_user_processor_interval_seconds", 60
        )

        # --- export_user_data config ---
        export_user_data_requests_per_burst = config.get(
            "export_user_data_requests_per_burst", 3
        )
        export_user_data_burst_duration_seconds = config.get(
            "export_user_data_burst_duration_seconds", 60
        )
        export_user_data_processor_interval_seconds = config.get(
            "export_user_data_processor_interval_seconds", 60
        )
        export_user_data_output_dir = config.get(
            "export_user_data_output_dir", "/tmp/pangea-export-user-data"
        )
        if not isinstance(export_user_data_output_dir, str):
            raise ValueError('Config "export_user_data_output_dir" must be a string')
        if not export_user_data_output_dir.strip():
            raise ValueError('Config "export_user_data_output_dir" cannot be empty')

        cms_base_url = config.get("cms_base_url")
        if not isinstance(cms_base_url, str):
            raise ValueError('Config "cms_base_url" is required and must be a string')
        if not cms_base_url.strip():
            raise ValueError('Config "cms_base_url" cannot be empty')

        cms_service_api_key = config.get("cms_service_api_key")
        if not isinstance(cms_service_api_key, str):
            raise ValueError(
                'Config "cms_service_api_key" is required and must be a string'
            )
        if not cms_service_api_key.strip():
            raise ValueError('Config "cms_service_api_key" cannot be empty')

        # --- limit_user_directory config ---
        limit_user_directory_public_attribute_search_path = config.get(
            "limit_user_directory_public_attribute_search_path", None
        )
        if limit_user_directory_public_attribute_search_path is not None:
            if not isinstance(limit_user_directory_public_attribute_search_path, str):
                raise ValueError(
                    'Config "limit_user_directory_public_attribute_search_path" must be a string'
                )
            if (
                re.match(
                    r"^[a-z0-9_]+(\.[a-z0-9_]+)*$",
                    limit_user_directory_public_attribute_search_path,
                )
                is None
            ):
                raise ValueError(
                    'Config "limit_user_directory_public_attribute_search_path" must be in dot-syntax (i.e. profile.user_settings.public)'
                )

        limit_user_directory_whitelist_requester_id_patterns = config.get(
            "limit_user_directory_whitelist_requester_id_patterns", []
        )
        if not isinstance(limit_user_directory_whitelist_requester_id_patterns, list):
            raise ValueError(
                'Config "limit_user_directory_whitelist_requester_id_patterns" must be a list'
            )
        for pattern in limit_user_directory_whitelist_requester_id_patterns:
            if not isinstance(pattern, str):
                raise ValueError(
                    'Config "limit_user_directory_whitelist_requester_id_patterns" must be a list of strings'
                )

        limit_user_directory_whitelist_candidate_user_id_patterns = config.get(
            "limit_user_directory_whitelist_candidate_user_id_patterns", []
        )
        if not isinstance(
            limit_user_directory_whitelist_candidate_user_id_patterns, list
        ):
            raise ValueError(
                'Config "limit_user_directory_whitelist_candidate_user_id_patterns" must be a list'
            )
        for pattern in limit_user_directory_whitelist_candidate_user_id_patterns:
            if not isinstance(pattern, str):
                raise ValueError(
                    'Config "limit_user_directory_whitelist_candidate_user_id_patterns" must be a list of strings'
                )

        limit_user_directory_filter_search_if_missing_public_attribute = config.get(
            "limit_user_directory_filter_search_if_missing_public_attribute", True
        )
        if not isinstance(
            limit_user_directory_filter_search_if_missing_public_attribute, bool
        ):
            raise ValueError(
                'Config "limit_user_directory_filter_search_if_missing_public_attribute" must be a boolean'
            )

        # --- user_directory_search config ---
        user_directory_search_requests_per_burst = config.get(
            "user_directory_search_requests_per_burst", 10
        )
        user_directory_search_burst_duration_seconds = config.get(
            "user_directory_search_burst_duration_seconds", 60
        )

        # --- find_user_by_email config ---
        find_user_by_email_requests_per_burst = config.get(
            "find_user_by_email_requests_per_burst", 10
        )
        if (
            not isinstance(find_user_by_email_requests_per_burst, int)
            or find_user_by_email_requests_per_burst < 1
        ):
            raise ValueError(
                "find_user_by_email_requests_per_burst must be an integer >= 1"
            )
        find_user_by_email_burst_duration_seconds = config.get(
            "find_user_by_email_burst_duration_seconds", 60
        )
        if (
            not isinstance(find_user_by_email_burst_duration_seconds, int)
            or find_user_by_email_burst_duration_seconds < 1
        ):
            raise ValueError(
                "find_user_by_email_burst_duration_seconds must be an integer >= 1"
            )
        find_user_by_email_rate_limit_exempt_user_ids = config.get(
            "find_user_by_email_rate_limit_exempt_user_ids", []
        )
        if not isinstance(
            find_user_by_email_rate_limit_exempt_user_ids, list
        ) or not all(
            isinstance(u, str) and u.startswith("@") and ":" in u
            for u in find_user_by_email_rate_limit_exempt_user_ids
        ):
            raise ValueError(
                "find_user_by_email_rate_limit_exempt_user_ids must be a list of "
                "full Matrix user IDs"
            )

        # --- remove_email_pusher config ---
        remove_email_pusher_requests_per_burst = config.get(
            "remove_email_pusher_requests_per_burst", 10
        )
        if (
            not isinstance(remove_email_pusher_requests_per_burst, int)
            or remove_email_pusher_requests_per_burst < 1
        ):
            raise ValueError(
                "remove_email_pusher_requests_per_burst must be an integer >= 1"
            )
        remove_email_pusher_burst_duration_seconds = config.get(
            "remove_email_pusher_burst_duration_seconds", 60
        )
        if (
            not isinstance(remove_email_pusher_burst_duration_seconds, int)
            or remove_email_pusher_burst_duration_seconds < 1
        ):
            raise ValueError(
                "remove_email_pusher_burst_duration_seconds must be an integer >= 1"
            )

        # --- course_member_emails config ---
        analytics_forward = parse_analytics_forward_config(
            config.get(ANALYTICS_FORWARD_CONFIG_KEY)
        )

        course_member_emails_enabled = config.get("course_member_emails_enabled", False)
        if not isinstance(course_member_emails_enabled, bool):
            raise ValueError('Config "course_member_emails_enabled" must be a boolean')
        course_member_emails_requests_per_burst = config.get(
            "course_member_emails_requests_per_burst", 20
        )
        if (
            isinstance(course_member_emails_requests_per_burst, bool)
            or not isinstance(course_member_emails_requests_per_burst, int)
            or course_member_emails_requests_per_burst < 1
        ):
            raise ValueError(
                "course_member_emails_requests_per_burst must be an integer >= 1"
            )
        course_member_emails_burst_duration_seconds = config.get(
            "course_member_emails_burst_duration_seconds", 60
        )
        if (
            isinstance(course_member_emails_burst_duration_seconds, bool)
            or not isinstance(course_member_emails_burst_duration_seconds, int)
            or course_member_emails_burst_duration_seconds < 1
        ):
            raise ValueError(
                "course_member_emails_burst_duration_seconds must be an integer >= 1"
            )

        # --- member_analytics_profiles config ---
        member_analytics_profiles_limits: Dict[str, int] = {}
        for key, default in (
            ("member_analytics_profiles_requests_per_burst", 30),
            ("member_analytics_profiles_burst_duration_seconds", 60),
        ):
            value = config.get(key, default)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{key} must be an integer >= 1")
            member_analytics_profiles_limits[key] = value

        # --- safety incidents config ---
        safety_limits: Dict[str, int] = {}
        for key, default in (
            ("safety_report_requests_per_burst", 30),
            ("safety_report_burst_duration_seconds", 60),
            ("safety_incidents_requests_per_burst", 60),
            ("safety_incidents_burst_duration_seconds", 60),
        ):
            value = config.get(key, default)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{key} must be an integer >= 1")
            safety_limits[key] = value

        # --- register_email config ---
        register_email_requests_per_burst = config.get(
            "register_email_requests_per_burst", 5
        )
        register_email_burst_duration_seconds = config.get(
            "register_email_burst_duration_seconds", 60
        )

        # --- email_policy config ---
        email_policy_enabled = config.get("email_policy_enabled", True)
        if not isinstance(email_policy_enabled, bool):
            raise ValueError("email_policy_enabled must be a boolean")

        # --- invite_by_email config ---
        invite_by_email_requests_per_burst = config.get(
            "invite_by_email_requests_per_burst", 5
        )
        invite_by_email_burst_duration_seconds = config.get(
            "invite_by_email_burst_duration_seconds", 60
        )
        app_base_url = config.get("app_base_url", "https://app.pangea.chat")
        # Where an instructor's Canvas launch completes the course connect.
        admin_dash_base_url = config.get(
            "admin_dash_base_url", "https://admin.pangea.chat"
        )
        if not isinstance(admin_dash_base_url, str) or not admin_dash_base_url:
            raise ValueError("admin_dash_base_url must be a non-empty string")

        # --- send_push config ---
        send_push_requests_per_burst = config.get("send_push_requests_per_burst", 10)
        if send_push_requests_per_burst < 1:
            raise ValueError("send_push_requests_per_burst must be >= 1")

        send_push_burst_duration_seconds = config.get(
            "send_push_burst_duration_seconds", 1
        )
        if send_push_burst_duration_seconds < 1:
            raise ValueError("send_push_burst_duration_seconds must be >= 1")

        send_push_sygnal_url = config.get("send_push_sygnal_url")
        if send_push_sygnal_url is not None:
            if not isinstance(send_push_sygnal_url, str):
                raise ValueError('Config "send_push_sygnal_url" must be a string')
            if not send_push_sygnal_url.strip():
                raise ValueError('Config "send_push_sygnal_url" must not be empty')

        send_push_allowed_sygnal_urls = config.get("send_push_allowed_sygnal_urls", [])
        if not isinstance(send_push_allowed_sygnal_urls, list) or not all(
            isinstance(url, str) and url.strip()
            for url in send_push_allowed_sygnal_urls
        ):
            raise ValueError(
                'Config "send_push_allowed_sygnal_urls" must be a list of URLs'
            )

        # --- notice_delivery config ---
        notice_email_enabled = config.get("notice_email_enabled", False)
        if not isinstance(notice_email_enabled, bool):
            raise ValueError('Config "notice_email_enabled" must be a boolean')
        notice_missed_message_unsubscribe_enabled = config.get(
            "notice_missed_message_unsubscribe_enabled", False
        )
        if not isinstance(notice_missed_message_unsubscribe_enabled, bool):
            raise ValueError(
                'Config "notice_missed_message_unsubscribe_enabled" must be a boolean'
            )
        notice_suppress_notice_push_rules = config.get(
            "notice_suppress_notice_push_rules", True
        )
        if not isinstance(notice_suppress_notice_push_rules, bool):
            raise ValueError(
                'Config "notice_suppress_notice_push_rules" must be a boolean'
            )
        open_session_notice_bot_user_id = config.get("open_session_notice_bot_user_id")
        if open_session_notice_bot_user_id is not None and (
            not isinstance(open_session_notice_bot_user_id, str)
            or not open_session_notice_bot_user_id.startswith("@")
            or ":" not in open_session_notice_bot_user_id
        ):
            raise ValueError(
                'Config "open_session_notice_bot_user_id" must be a Matrix user id'
            )
        quest_courses_bot_user_id = config.get("quest_courses_bot_user_id")
        if quest_courses_bot_user_id is not None and (
            not isinstance(quest_courses_bot_user_id, str)
            or not quest_courses_bot_user_id.startswith("@")
            or ":" not in quest_courses_bot_user_id
        ):
            raise ValueError(
                'Config "quest_courses_bot_user_id" must be a Matrix user id'
            )
        notice_token_secret = config.get("notice_token_secret")
        if notice_token_secret is not None and (
            not isinstance(notice_token_secret, str) or not notice_token_secret.strip()
        ):
            raise ValueError('Config "notice_token_secret" must be a non-empty string')
        notice_token_ttl_days = config.get("notice_token_ttl_days", 90)
        if not isinstance(notice_token_ttl_days, int) or notice_token_ttl_days < 1:
            raise ValueError('Config "notice_token_ttl_days" must be an integer >= 1')
        notice_email_postal_address = config.get("notice_email_postal_address")
        if notice_email_postal_address is not None and not isinstance(
            notice_email_postal_address, str
        ):
            raise ValueError('Config "notice_email_postal_address" must be a string')
        if notice_email_enabled and not (
            isinstance(notice_email_postal_address, str)
            and notice_email_postal_address.strip()
        ):
            # Marketing-classified mail must carry the sender's postal address;
            # refusing to enable email without one keeps that invariant in config.
            raise ValueError(
                'Config "notice_email_postal_address" is required when '
                '"notice_email_enabled" is true'
            )
        notice_public_requests_per_burst = config.get(
            "notice_public_requests_per_burst", 30
        )
        if (
            not isinstance(notice_public_requests_per_burst, int)
            or notice_public_requests_per_burst < 1
        ):
            raise ValueError('Config "notice_public_requests_per_burst" must be >= 1')
        notice_public_burst_duration_seconds = config.get(
            "notice_public_burst_duration_seconds", 60
        )
        if (
            not isinstance(notice_public_burst_duration_seconds, int)
            or notice_public_burst_duration_seconds < 1
        ):
            raise ValueError(
                'Config "notice_public_burst_duration_seconds" must be >= 1'
            )

        # --- blocked_join_gate config ---
        notice_admin_limits = {}
        for key, default in (
            ("notice_admin_requests_per_minute", 600),
            ("notice_admin_burst", 100),
        ):
            value = config.get(key, default)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f'Config "{key}" must be an integer >= 1')
            notice_admin_limits[key] = value
        notice_external_link_hosts = config.get(
            "notice_external_link_hosts", list(DEFAULT_NOTICE_EXTERNAL_LINK_HOSTS)
        )
        if not isinstance(notice_external_link_hosts, list) or not all(
            isinstance(host, str) and host.strip() and "/" not in host
            for host in notice_external_link_hosts
        ):
            raise ValueError(
                'Config "notice_external_link_hosts" must be a list of host names'
            )
        notice_external_link_hosts = [
            host.strip().lower() for host in notice_external_link_hosts
        ]

        blocked_join_gate_enabled = config.get("blocked_join_gate_enabled", True)
        if not isinstance(blocked_join_gate_enabled, bool):
            raise ValueError('Config "blocked_join_gate_enabled" must be a boolean')

        always_reachable = config.get("protected_courses_always_reachable", [])
        if not isinstance(always_reachable, list) or not all(
            isinstance(u, str) and u.startswith("@") and ":" in u
            for u in always_reachable
        ):
            raise ValueError(
                "protected_courses_always_reachable must be a list of full Matrix"
                " user IDs"
            )

        course_default_chats_enabled = config.get("course_default_chats_enabled", True)
        if not isinstance(course_default_chats_enabled, bool):
            raise ValueError('Config "course_default_chats_enabled" must be a boolean')

        course_session_admins_enabled = config.get(
            "course_session_admins_enabled", True
        )
        if not isinstance(course_session_admins_enabled, bool):
            raise ValueError('Config "course_session_admins_enabled" must be a boolean')

        # --- delayed_push config ---
        delayed_push = config.get("delayed_push", {})
        if delayed_push is None:
            delayed_push = {}
        if not isinstance(delayed_push, dict):
            raise ValueError('Config "delayed_push" must be an object')

        delayed_push_enabled = delayed_push.get("enabled", False)
        if not isinstance(delayed_push_enabled, bool):
            raise ValueError('Config "delayed_push.enabled" must be a boolean')

        delayed_push_delay_ms = delayed_push.get("delay_ms", 60_000)
        if not isinstance(delayed_push_delay_ms, int) or delayed_push_delay_ms < 1:
            raise ValueError('Config "delayed_push.delay_ms" must be an integer >= 1')

        delayed_push_max_delay_ms = delayed_push.get("max_delay_ms", 600_000)
        if (
            not isinstance(delayed_push_max_delay_ms, int)
            or delayed_push_max_delay_ms < 1
        ):
            raise ValueError(
                'Config "delayed_push.max_delay_ms" must be an integer >= 1'
            )
        if delayed_push_max_delay_ms < delayed_push_delay_ms:
            raise ValueError(
                'Config "delayed_push.max_delay_ms" must be >= delayed_push.delay_ms'
            )

        delayed_push_require_synapse_version = delayed_push.get(
            "require_synapse_version", AUDITED_SYNAPSE_VERSION
        )
        if not isinstance(delayed_push_require_synapse_version, str):
            raise ValueError(
                'Config "delayed_push.require_synapse_version" must be a string'
            )
        if not delayed_push_require_synapse_version.strip():
            raise ValueError(
                'Config "delayed_push.require_synapse_version" must not be empty'
            )

        # --- moderation config ---
        moderation = config.get("moderation", {})
        if moderation is None:
            moderation = {}
        if not isinstance(moderation, dict):
            raise ValueError('Config "moderation" must be an object')

        # Unknown keys are refused, and this is a security check rather than
        # tidiness. Every key in this block is a switch that turns moderation
        # ON; ignoring one an operator misspelled means `tier1_enable: true`
        # parses cleanly, both tiers stay dark, no callback is registered and
        # nothing is logged at any level. The operator's next signal is a
        # moderation incident. `get` with a default cannot detect that - only
        # comparing the keys present against the keys that exist can.
        unknown_moderation_keys = sorted(
            str(key) for key in moderation if key not in _MODERATION_CONFIG_KEYS
        )
        if unknown_moderation_keys:
            raise ValueError(
                'Config "moderation" has unknown keys '
                f"{unknown_moderation_keys}; known keys are "
                f"{sorted(_MODERATION_CONFIG_KEYS)}"
            )

        moderation_tier1_enabled = moderation.get("tier1_enabled", False)
        if not isinstance(moderation_tier1_enabled, bool):
            raise ValueError('Config "moderation.tier1_enabled" must be a boolean')

        # Validated against libphonenumber's own region list, not just for
        # shape: every wrong value here - an empty list, "us", "US " - is a
        # string of the right type that the matcher finds no numbers for, so
        # the phone rule silently does not run. See tier1_prefilter.
        moderation_tier1_phone_regions = tier1_prefilter.validate_phone_regions(
            moderation.get("tier1_phone_regions", ["US"])
        )

        moderation_tier2_enabled = moderation.get("tier2_enabled", False)
        if not isinstance(moderation_tier2_enabled, bool):
            raise ValueError('Config "moderation.tier2_enabled" must be a boolean')

        # Default true: nothing else moderates an activity session. See the
        # field on `PangeaChatConfig` for the verification behind that.
        moderation_tier2_moderate_activity_rooms = moderation.get(
            "tier2_moderate_activity_rooms", True
        )
        if not isinstance(moderation_tier2_moderate_activity_rooms, bool):
            raise ValueError(
                'Config "moderation.tier2_moderate_activity_rooms" must be a ' "boolean"
            )

        moderation_choreo_base_url = moderation.get("choreo_base_url", None)
        moderation_choreo_access_token = moderation.get("choreo_access_token", None)
        if moderation_tier2_enabled:
            # Refuse a half-configured Tier 2 at startup rather than failing
            # (open, hence silently) on every message later.
            if (
                not isinstance(moderation_choreo_base_url, str)
                or not moderation_choreo_base_url.strip()
            ):
                raise ValueError(
                    'Config "moderation.choreo_base_url" is required when '
                    "moderation.tier2_enabled is true"
                )
            # Present is not the same as usable, and the difference is the whole
            # point of refusing a half-configured Tier 2: a non-empty string
            # that is not a URL we can fetch - "ftp://choreo.invalid",
            # "choreo.invalid" with no scheme - passes a presence check,
            # starts cleanly, and then fails on every single message inside the
            # fail-open handler, which is silence. A startup failure names the
            # problem once; the alternative names it never.
            moderation_choreo_base_url = _validate_choreo_base_url(
                moderation_choreo_base_url
            )
            if (
                not isinstance(moderation_choreo_access_token, str)
                or not moderation_choreo_access_token.strip()
            ):
                raise ValueError(
                    'Config "moderation.choreo_access_token" is required when '
                    "moderation.tier2_enabled is true"
                )

        # The retired regex key is refused rather than translated. The two
        # grammars overlap with different meanings, so any automatic
        # conversion could silently widen an exemption - and an exempt sender
        # skips both tiers. See moderation/exempt.py.
        # Presence of the key is what is refused, not its value: an operator
        # who wrote `exempt_user_id_patterns:` with nothing after it still
        # believes an exemption policy is configured, and silently accepting
        # it would leave them believing it after an upgrade changed the key.
        _ABSENT = object()
        legacy_exempt = moderation.get(moderation_exempt.LEGACY_CONFIG_KEY, _ABSENT)
        if legacy_exempt is not _ABSENT:
            raise ValueError(
                moderation_exempt.legacy_key_error(
                    [str(value) for value in legacy_exempt]
                    if isinstance(legacy_exempt, (list, tuple))
                    else [] if legacy_exempt is None else [str(legacy_exempt)]
                )
            )

        moderation_exempt_user_id_globs = moderation.get(
            moderation_exempt.CONFIG_KEY, []
        )
        if not isinstance(moderation_exempt_user_id_globs, list) or not all(
            isinstance(pat, str) for pat in moderation_exempt_user_id_globs
        ):
            raise ValueError(
                f'Config "moderation.{moderation_exempt.CONFIG_KEY}" must be a '
                "list of strings"
            )
        for pat in moderation_exempt_user_id_globs:
            # Validated here so a bad value fails startup once instead of
            # being re-discovered on every message in the send path.
            moderation_exempt.validate_glob(pat)
            if moderation_exempt.matches_every_sender(pat):
                # Not an error: exempting everyone is a decision an operator
                # is allowed to make. Naming it is what makes it a deliberate
                # one rather than a typo nobody notices.
                logger.warning(
                    'Config "moderation.%s" entry %r exempts every sender on '
                    "every homeserver, disabling moderation for all of them",
                    moderation_exempt.CONFIG_KEY,
                    pat,
                )

        if (
            moderation_tier2_enabled
            and moderation_tier2_moderate_activity_rooms
            and not moderation_exempt_user_id_globs
        ):
            # Not an error - an operator may genuinely have no bot - but it is
            # the one configuration in which this release changes what learners
            # SEE. Tier 2 now enters activity rooms, where the bot is a
            # participant rather than a bystander, so with no exemption
            # configured the bot's own replies are moderated for the first
            # time and a flagged one would be redacted out of the session.
            # That is a visible product regression, and an operator who reads
            # this line before a rollout does not ship it.
            logger.warning(
                'Config "moderation.tier2_moderate_activity_rooms" is true '
                'and "moderation.%s" is empty: Tier 2 now checks activity '
                "rooms, so the bot's own messages will be moderated and may "
                "be redacted. List the bot's Matrix ID to exempt it.",
                moderation_exempt.CONFIG_KEY,
            )

        moderation_redaction_reason_prefix = moderation.get(
            "redaction_reason_prefix", "Removed by Pangea content moderation"
        )
        if (
            not isinstance(moderation_redaction_reason_prefix, str)
            or not moderation_redaction_reason_prefix.strip()
        ):
            raise ValueError(
                'Config "moderation.redaction_reason_prefix" must be a non-empty string'
            )

        # What a refused learner is told. Validated here so a misspelled rule
        # name fails startup: the default underneath an unrecognised key keeps
        # working, so at runtime an override that never took effect is
        # indistinguishable from one that did.
        moderation_tier1_refusal_messages = moderation_refusal.validate_messages(
            moderation.get(moderation_refusal.CONFIG_KEY, None)
        )

        # How severe a flagged category has to be before Tier 2 deletes the
        # message. Validated here for the same reason as the wording above,
        # and with one extra refusal: a self-harm category cannot be given a
        # threshold, because that disposition is preserve at any score and a
        # setting that appears to control it would be a lie.
        moderation_tier2_category_thresholds = moderation_severity.validate_thresholds(
            moderation.get(moderation_severity.CONFIG_KEY, None)
        )

        # Bounds, not just types. Every one of these sizes a buffer, a pool or
        # a deadline, and a zero or a negative would not fail loudly - it
        # would produce a queue that accepts nothing, a pool with no workers,
        # or a deadline that has already expired, all of which look like "Tier
        # 2 is on and silently checks nothing".
        moderation_tier2_workers = _moderation_int(
            moderation, "tier2_workers", 1, 64, 16
        )
        moderation_tier2_queue_size = _moderation_int(
            moderation, "tier2_queue_size", 1, 10_000, 1_024
        )
        # Upper bound 256 rather than "as many as you like": one call carries
        # every text in the batch, the endpoint reads 10,000 characters of
        # each, and a batch large enough to build a multi-megabyte request
        # body trades the drop this exists to prevent for a timeout. It is
        # also the blast radius of one lost call.
        moderation_tier2_max_batch = _moderation_int(
            moderation, "tier2_max_batch", 1, 256, 32
        )
        # Bounded below at 1,000 rather than 1: a cap under one message's
        # worth of characters would make every batch a batch of one, which is
        # batching switched off by a number nobody would read that way. The
        # upper bound is an order of magnitude above the peer's own 40,000,
        # which is room for a peer that raises its cap and a refusal for an
        # operator who invents one.
        moderation_tier2_max_batch_chars = _moderation_int(
            moderation, "tier2_max_batch_chars", 1_000, 400_000, 40_000
        )
        # Lower bound 0.0, which disables the linger outright: opportunistic
        # batching over whatever is already queued still works, and an
        # operator who wants provably zero added latency can ask for it.
        moderation_tier2_batch_max_wait_seconds = _moderation_float(
            moderation, "tier2_batch_max_wait_seconds", 0.0, 5.0, 0.02
        )
        moderation_tier2_breaker_failure_threshold = _moderation_int(
            moderation, "tier2_breaker_failure_threshold", 1, 1_000, 5
        )
        moderation_tier2_request_timeout_seconds = _moderation_float(
            moderation, "tier2_request_timeout_seconds", 0.1, 120.0, 15.0
        )
        moderation_tier2_breaker_cooldown_seconds = _moderation_float(
            moderation, "tier2_breaker_cooldown_seconds", 1.0, 3_600.0, 30.0
        )
        moderation_tier2_breaker_max_cooldown_seconds = _moderation_float(
            moderation, "tier2_breaker_max_cooldown_seconds", 1.0, 86_400.0, 300.0
        )
        moderation_tier2_drain_timeout_seconds = _moderation_float(
            moderation, "tier2_drain_timeout_seconds", 0.0, 300.0, 10.0
        )
        moderation_tier2_supervisor_interval_seconds = _moderation_float(
            moderation, "tier2_supervisor_interval_seconds", 1.0, 3_600.0, 30.0
        )
        if (
            moderation_tier2_breaker_max_cooldown_seconds
            < moderation_tier2_breaker_cooldown_seconds
        ):
            raise ValueError(
                'Config "moderation.tier2_breaker_max_cooldown_seconds" must '
                "be at least moderation.tier2_breaker_cooldown_seconds; the "
                "cooldown doubles up to the maximum, so a maximum below it "
                "would shorten the first cooldown rather than cap the last"
            )

        # --- name_checks config (client#10023) ---
        name_checks = config.get("name_checks", {})
        if name_checks is None:
            name_checks = {}
        if not isinstance(name_checks, dict):
            raise ValueError('Config "name_checks" must be an object')
        # Unknown keys are refused for the same reason moderation's are: a
        # misspelt switch would otherwise leave names unchecked in silence.
        unknown_name_check_keys = sorted(set(name_checks) - _NAME_CHECKS_KEYS)
        if unknown_name_check_keys:
            raise ValueError(
                f'Config "name_checks" has unknown keys {unknown_name_check_keys}'
            )
        name_checks_enabled = name_checks.get("enabled", False)
        if not isinstance(name_checks_enabled, bool):
            raise ValueError('Config "name_checks.enabled" must be a boolean')
        name_checks_require_synapse_version = name_checks.get(
            "require_synapse_version", NAME_CHECKS_AUDITED_SYNAPSE_VERSION
        )
        if (
            not isinstance(name_checks_require_synapse_version, str)
            or not name_checks_require_synapse_version.strip()
        ):
            raise ValueError(
                'Config "name_checks.require_synapse_version" must be a '
                "non-empty string"
            )
        name_checks_refuse_on_full_word_list = name_checks.get(
            "refuse_on_full_word_list", True
        )
        if not isinstance(name_checks_refuse_on_full_word_list, bool):
            raise ValueError(
                'Config "name_checks.refuse_on_full_word_list" must be a boolean'
            )
        # Off until the dashboard accepts a name incident: until then the
        # ingest refuses it, and one open refusal stops every course's Safety
        # page from reading as up to date (synapse-pangea-chat#455).
        name_checks_record_self_harm_incidents = name_checks.get(
            "record_self_harm_incidents", False
        )
        if not isinstance(name_checks_record_self_harm_incidents, bool):
            raise ValueError(
                'Config "name_checks.record_self_harm_incidents" must be a boolean'
            )
        name_checks_score_limits = validate_name_score_limits(
            name_checks.get("score_limits", None)
        )
        name_checks_request_timeout_seconds = _positive_seconds(
            name_checks,
            "name_checks",
            "request_timeout_seconds",
            NAME_CHECKS_DEFAULT_TIMEOUT_SECONDS,
        )
        name_checks_names_check_timeout_seconds = _positive_seconds(
            name_checks,
            "name_checks",
            "names_check_timeout_seconds",
            NAME_CHECKS_DEFAULT_NAMES_CHECK_TIMEOUT_SECONDS,
        )
        if name_checks_enabled:
            # The check calls the moderation service chat uses; refuse a
            # half-configured one at startup rather than saving every name
            # unverified later.
            if (
                not isinstance(moderation_choreo_base_url, str)
                or not moderation_choreo_base_url.strip()
                or not isinstance(moderation_choreo_access_token, str)
                or not moderation_choreo_access_token.strip()
            ):
                raise ValueError(
                    'Config "name_checks.enabled" needs '
                    "moderation.choreo_base_url and "
                    "moderation.choreo_access_token"
                )
            moderation_choreo_base_url = _validate_choreo_base_url(
                moderation_choreo_base_url
            )

        # --- support_bot config ---
        support_bot = config.get("support_bot") or {}
        if not isinstance(support_bot, dict):
            raise ValueError('Config "support_bot" must be an object')
        unknown_support_keys = sorted(
            str(key) for key in support_bot if key not in _SUPPORT_BOT_CONFIG_KEYS
        )
        if unknown_support_keys:
            raise ValueError(
                f'Config "support_bot" has unknown keys {unknown_support_keys}; '
                f"known keys are {sorted(_SUPPORT_BOT_CONFIG_KEYS)}"
            )
        support_bot_user_id = support_bot.get("user_id")
        support_bot_email = support_bot.get("email", "support@pangea.chat")
        if not isinstance(support_bot_email, str) or "@" not in support_bot_email:
            raise ValueError('Config "support_bot.email" must be an email address')
        support_bot_daily_reply_limit = support_bot.get("daily_reply_limit", 40)
        support_bot_daily_message_limit = support_bot.get("daily_message_limit", 80)
        support_bot_suggestion_gap_minutes = support_bot.get(
            "suggestion_gap_minutes", 1440
        )
        for name, limit in (
            ("daily_reply_limit", support_bot_daily_reply_limit),
            ("daily_message_limit", support_bot_daily_message_limit),
            ("suggestion_gap_minutes", support_bot_suggestion_gap_minutes),
        ):
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                raise ValueError(
                    f'Config "support_bot.{name}" must be a whole number above zero'
                )
        # Only the past day of the chat is read for it.
        if support_bot_suggestion_gap_minutes > 1440:
            raise ValueError(
                'Config "support_bot.suggestion_gap_minutes" must be at most 1440'
            )
        if support_bot and support_bot_user_id is None:
            raise ValueError('Config "support_bot.user_id" is required')
        if support_bot_user_id is not None:
            if not isinstance(support_bot_user_id, str) or not UserID.is_valid(
                support_bot_user_id
            ):
                raise ValueError('Config "support_bot.user_id" must be a Matrix ID')
            # The bot calls the choreographer as chat moderation does; refuse a
            # half-configured one at startup rather than failing every user.
            if (
                not isinstance(moderation_choreo_base_url, str)
                or not moderation_choreo_base_url.strip()
                or not isinstance(moderation_choreo_access_token, str)
                or not moderation_choreo_access_token.strip()
            ):
                raise ValueError(
                    'Config "support_bot" needs moderation.choreo_base_url and '
                    "moderation.choreo_access_token"
                )
            moderation_choreo_base_url = _validate_choreo_base_url(
                moderation_choreo_base_url
            )
            # A removed reply takes the quiet rule's record with it, and the
            # user is left without the answer.
            if (moderation_tier1_enabled or moderation_tier2_enabled) and not any(
                moderation_exempt.glob_match(glob, support_bot_user_id)
                for glob in moderation_exempt_user_id_globs
            ):
                raise ValueError(
                    'Config "support_bot.user_id" must be listed in '
                    f"moderation.{moderation_exempt.CONFIG_KEY} while moderation is on"
                )

        support_bot_team_user_id = support_bot.get("team_user_id")
        if support_bot_team_user_id is not None and (
            not isinstance(support_bot_team_user_id, str)
            or not UserID.is_valid(support_bot_team_user_id)
            or support_bot_team_user_id == support_bot_user_id
        ):
            raise ValueError(
                'Config "support_bot.team_user_id" must be the Matrix ID of an '
                "account other than support_bot.user_id"
            )

        student_invitation_rate_limits = parse_rate_limits(config)

        # --- lti config ---
        # An unusable block does not stop Synapse: the LTI endpoints alone stay
        # down (register_lti logs why), so a bad secret cannot take the whole
        # homeserver offline.
        lti_settings: Optional[LtiSettings] = None
        lti_config_error: Optional[str] = None
        if "lti" in config:
            try:
                lti_settings = parse_lti_config(config["lti"])
            except LtiConfigError as e:
                lti_config_error = str(e)

        return PangeaChatConfig(
            student_invitation_rate_limits=student_invitation_rate_limits,
            support_bot_user_id=support_bot_user_id,
            support_bot_team_user_id=support_bot_team_user_id,
            support_bot_email=support_bot_email,
            support_bot_daily_reply_limit=support_bot_daily_reply_limit,
            support_bot_daily_message_limit=support_bot_daily_message_limit,
            support_bot_suggestion_gap_minutes=support_bot_suggestion_gap_minutes,
            lti=lti_settings,
            lti_config_error=lti_config_error,
            public_courses_burst_duration_seconds=public_courses_burst_duration_seconds,
            public_courses_requests_per_burst=public_courses_requests_per_burst,
            course_plan_state_event_type=course_plan_state_event_type,
            public_courses_cms_cache_ttl_seconds=public_courses_cms_cache_ttl_seconds,
            public_courses_backfill_l2=public_courses_backfill_l2,
            room_preview_state_event_types=all_event_types,
            room_preview_burst_duration_seconds=room_preview_burst_duration_seconds,
            room_preview_requests_per_burst=room_preview_requests_per_burst,
            discussion_room_capacity=discussion_room_capacity,
            discussion_room_choreo_base_url=discussion_room_choreo_base_url,
            knock_with_code_requests_per_burst=knock_with_code_requests_per_burst,
            knock_with_code_burst_duration_seconds=knock_with_code_burst_duration_seconds,
            course_claim_response_hold_seconds=float(
                course_claim_response_hold_seconds
            ),
            preview_with_code_requests_per_burst=preview_with_code_requests_per_burst,
            preview_with_code_burst_duration_seconds=preview_with_code_burst_duration_seconds,
            preview_with_code_state_event_types=preview_with_code_state_event_types,
            delete_room_requests_per_burst=delete_room_requests_per_burst,
            delete_room_burst_duration_seconds=delete_room_burst_duration_seconds,
            delete_room_purge_delay_seconds=delete_room_purge_delay_seconds,
            user_activity_requests_per_burst=user_activity_requests_per_burst,
            user_activity_burst_duration_seconds=user_activity_burst_duration_seconds,
            user_activity_notification_bot_user_id=user_activity_notification_bot_user_id,
            user_activity_refresh_interval_seconds=user_activity_refresh_interval_seconds,
            user_activity_refresh_on_read=user_activity_refresh_on_read,
            delete_user_requests_per_burst=delete_user_requests_per_burst,
            delete_user_burst_duration_seconds=delete_user_burst_duration_seconds,
            delete_user_schedule_delay_seconds=delete_user_schedule_delay_seconds,
            delete_user_processor_interval_seconds=delete_user_processor_interval_seconds,
            export_user_data_requests_per_burst=export_user_data_requests_per_burst,
            export_user_data_burst_duration_seconds=export_user_data_burst_duration_seconds,
            export_user_data_processor_interval_seconds=export_user_data_processor_interval_seconds,
            export_user_data_output_dir=export_user_data_output_dir,
            cms_base_url=cms_base_url,
            cms_service_api_key=cms_service_api_key,
            limit_user_directory_public_attribute_search_path=limit_user_directory_public_attribute_search_path,
            limit_user_directory_whitelist_requester_id_patterns=limit_user_directory_whitelist_requester_id_patterns,
            limit_user_directory_whitelist_candidate_user_id_patterns=limit_user_directory_whitelist_candidate_user_id_patterns,
            limit_user_directory_filter_search_if_missing_public_attribute=limit_user_directory_filter_search_if_missing_public_attribute,
            user_directory_search_requests_per_burst=user_directory_search_requests_per_burst,
            user_directory_search_burst_duration_seconds=user_directory_search_burst_duration_seconds,
            find_user_by_email_requests_per_burst=find_user_by_email_requests_per_burst,
            find_user_by_email_burst_duration_seconds=find_user_by_email_burst_duration_seconds,
            find_user_by_email_rate_limit_exempt_user_ids=find_user_by_email_rate_limit_exempt_user_ids,
            remove_email_pusher_requests_per_burst=remove_email_pusher_requests_per_burst,
            remove_email_pusher_burst_duration_seconds=remove_email_pusher_burst_duration_seconds,
            course_member_emails_enabled=course_member_emails_enabled,
            analytics_forward=analytics_forward,
            course_member_emails_requests_per_burst=course_member_emails_requests_per_burst,
            course_member_emails_burst_duration_seconds=course_member_emails_burst_duration_seconds,
            member_analytics_profiles_requests_per_burst=member_analytics_profiles_limits[
                "member_analytics_profiles_requests_per_burst"
            ],
            member_analytics_profiles_burst_duration_seconds=member_analytics_profiles_limits[
                "member_analytics_profiles_burst_duration_seconds"
            ],
            safety_report_requests_per_burst=safety_limits[
                "safety_report_requests_per_burst"
            ],
            safety_report_burst_duration_seconds=safety_limits[
                "safety_report_burst_duration_seconds"
            ],
            safety_incidents_requests_per_burst=safety_limits[
                "safety_incidents_requests_per_burst"
            ],
            safety_incidents_burst_duration_seconds=safety_limits[
                "safety_incidents_burst_duration_seconds"
            ],
            register_email_requests_per_burst=register_email_requests_per_burst,
            register_email_burst_duration_seconds=register_email_burst_duration_seconds,
            email_policy_enabled=email_policy_enabled,
            invite_by_email_requests_per_burst=invite_by_email_requests_per_burst,
            invite_by_email_burst_duration_seconds=invite_by_email_burst_duration_seconds,
            app_base_url=app_base_url,
            admin_dash_base_url=admin_dash_base_url,
            send_push_requests_per_burst=send_push_requests_per_burst,
            send_push_burst_duration_seconds=send_push_burst_duration_seconds,
            send_push_sygnal_url=send_push_sygnal_url,
            send_push_allowed_sygnal_urls=send_push_allowed_sygnal_urls,
            notice_email_enabled=notice_email_enabled,
            notice_missed_message_unsubscribe_enabled=notice_missed_message_unsubscribe_enabled,
            notice_suppress_notice_push_rules=notice_suppress_notice_push_rules,
            open_session_notice_bot_user_id=open_session_notice_bot_user_id,
            quest_courses_bot_user_id=quest_courses_bot_user_id,
            notice_token_secret=notice_token_secret,
            notice_token_ttl_days=notice_token_ttl_days,
            notice_email_postal_address=notice_email_postal_address,
            notice_public_requests_per_burst=notice_public_requests_per_burst,
            notice_public_burst_duration_seconds=notice_public_burst_duration_seconds,
            notice_admin_requests_per_minute=notice_admin_limits[
                "notice_admin_requests_per_minute"
            ],
            notice_admin_burst=notice_admin_limits["notice_admin_burst"],
            notice_external_link_hosts=notice_external_link_hosts,
            delayed_push_enabled=delayed_push_enabled,
            delayed_push_delay_ms=delayed_push_delay_ms,
            delayed_push_max_delay_ms=delayed_push_max_delay_ms,
            delayed_push_require_synapse_version=delayed_push_require_synapse_version,
            name_checks_enabled=name_checks_enabled,
            name_checks_require_synapse_version=name_checks_require_synapse_version,
            name_checks_refuse_on_full_word_list=name_checks_refuse_on_full_word_list,
            name_checks_record_self_harm_incidents=(
                name_checks_record_self_harm_incidents
            ),
            name_checks_score_limits=name_checks_score_limits,
            name_checks_request_timeout_seconds=name_checks_request_timeout_seconds,
            name_checks_names_check_timeout_seconds=(
                name_checks_names_check_timeout_seconds
            ),
            blocked_join_gate_enabled=blocked_join_gate_enabled,
            protected_courses_always_reachable=always_reachable,
            course_default_chats_enabled=course_default_chats_enabled,
            course_session_admins_enabled=course_session_admins_enabled,
            moderation_tier1_enabled=moderation_tier1_enabled,
            moderation_tier1_phone_regions=moderation_tier1_phone_regions,
            moderation_tier2_enabled=moderation_tier2_enabled,
            moderation_choreo_base_url=moderation_choreo_base_url,
            moderation_choreo_access_token=moderation_choreo_access_token,
            moderation_exempt_user_id_globs=moderation_exempt_user_id_globs,
            moderation_redaction_reason_prefix=moderation_redaction_reason_prefix,
            moderation_tier1_refusal_messages=moderation_tier1_refusal_messages,
            moderation_tier2_category_thresholds=moderation_tier2_category_thresholds,
            moderation_tier2_moderate_activity_rooms=(
                moderation_tier2_moderate_activity_rooms
            ),
            moderation_tier2_workers=moderation_tier2_workers,
            moderation_tier2_queue_size=moderation_tier2_queue_size,
            moderation_tier2_max_batch=moderation_tier2_max_batch,
            moderation_tier2_max_batch_chars=moderation_tier2_max_batch_chars,
            moderation_tier2_batch_max_wait_seconds=(
                moderation_tier2_batch_max_wait_seconds
            ),
            moderation_tier2_request_timeout_seconds=(
                moderation_tier2_request_timeout_seconds
            ),
            moderation_tier2_breaker_failure_threshold=(
                moderation_tier2_breaker_failure_threshold
            ),
            moderation_tier2_breaker_cooldown_seconds=(
                moderation_tier2_breaker_cooldown_seconds
            ),
            moderation_tier2_breaker_max_cooldown_seconds=(
                moderation_tier2_breaker_max_cooldown_seconds
            ),
            moderation_tier2_drain_timeout_seconds=(
                moderation_tier2_drain_timeout_seconds
            ),
            moderation_tier2_supervisor_interval_seconds=(
                moderation_tier2_supervisor_interval_seconds
            ),
        )
