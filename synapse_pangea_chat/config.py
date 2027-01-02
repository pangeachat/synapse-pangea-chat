"""
Config for the Pangea Chat module.

Unified configuration combining all previously separate synapse module configs:
- public_courses (original synapse-pangea-chat)
- room_preview (from synapse-room-preview)
- room_code (from synapse-room-code)
- delete_room (from synapse-delete-room-rest-api)
- limit_user_directory (from synapse-limit-user-directory)
"""

from typing import TYPE_CHECKING, List, Mapping, Optional, Tuple

import attr

from synapse_pangea_chat.analytics_forward.config import AnalyticsForwardConfig
from synapse_pangea_chat.delayed_push.delayed_push import AUDITED_SYNAPSE_VERSION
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
    DEFAULT_SCORE_LIMITS as NAME_CHECKS_DEFAULT_SCORE_LIMITS,
)

if TYPE_CHECKING:
    from synapse_pangea_chat.lti.keys import LtiSettings
#: Hosts a notice's external destination may point at. A notice link is a
#: signed redirect, so an unlisted host would turn our mail into an open
#: redirect; the list is the booking page and the teacher dashboards.
DEFAULT_NOTICE_EXTERNAL_LINK_HOSTS = (
    "calendar.app.google",
    "admin.pangea.chat",
    "admin.staging.pangea.chat",
    # The website's course request and pricing pages, where the teacher funnel's
    # create_course and pricing steps point until the dashboard carries them.
    "pangea.chat",
)


@attr.s(auto_attribs=True, frozen=True)
class PangeaChatConfig:
    """Unified config for all Pangea Chat synapse modules."""

    # --- public_courses config ---
    public_courses_burst_duration_seconds: int = 120
    public_courses_requests_per_burst: int = 120
    course_plan_state_event_type: Optional[str] = None
    public_courses_cms_cache_ttl_seconds: int = 5
    # One-time repair of existing pangea.course_plan events (add l2, normalise
    # the plan id key). Off by default: the operator turns it on, deploys,
    # watches the summary log, and turns it off again.
    public_courses_backfill_l2: bool = False

    # --- room_preview config ---
    room_preview_state_event_types: List[str] = attr.Factory(list)
    room_preview_burst_duration_seconds: int = 60
    room_preview_requests_per_burst: int = 10

    _set_room_preview_state_event_types: Optional[set] = None

    @property
    def set_room_preview_state_event_types(self) -> set:
        if self._set_room_preview_state_event_types is not None:
            return self._set_room_preview_state_event_types
        return set(self.room_preview_state_event_types)

    # --- room_code config ---
    knock_with_code_requests_per_burst: int = 10
    knock_with_code_burst_duration_seconds: int = 60
    # How long knock_with_code holds its answer after a claim creates a course
    # (see KnockWithCode._hold_after_creation). 0 turns the hold off.
    course_claim_response_hold_seconds: float = 5.0

    # --- preview_with_code config ---
    preview_with_code_requests_per_burst: int = 5
    preview_with_code_burst_duration_seconds: int = 60
    preview_with_code_state_event_types: List[str] = attr.Factory(list)

    # --- delete_room config ---
    delete_room_requests_per_burst: int = 10
    delete_room_burst_duration_seconds: int = 60
    delete_room_purge_delay_seconds: int = 604800  # 7 days

    # --- user_activity config ---
    user_activity_requests_per_burst: int = 10
    user_activity_burst_duration_seconds: int = 60
    # Bot user ID used by the notification_cooldown_ms filter to identify bot DM rooms.
    # Required when using the notification_cooldown_ms query param. Also the
    # discussion rooms' facilitator bot (discussion-room.instructions.md).
    user_activity_notification_bot_user_id: Optional[str] = None
    # How often the kept activity table is brought up to date (seconds); 0 turns the loop off, leaving
    # the refresh route. refresh_on_read rebuilds the table on every read: for a small server only.
    user_activity_refresh_interval_seconds: int = 300
    user_activity_refresh_on_read: bool = False

    # --- delete_user config ---
    delete_user_requests_per_burst: int = 5
    delete_user_burst_duration_seconds: int = 60
    delete_user_schedule_delay_seconds: int = 7 * 24 * 60 * 60
    delete_user_processor_interval_seconds: int = 60

    # --- export_user_data config ---
    export_user_data_requests_per_burst: int = 3
    export_user_data_burst_duration_seconds: int = 60
    export_user_data_processor_interval_seconds: int = 60
    export_user_data_output_dir: str = "/tmp/pangea-export-user-data"
    cms_base_url: str = ""
    cms_service_api_key: str = ""

    # --- discussion_room config ---
    # Students a discussion room takes before the next student gets a new room.
    # Four, the roleplay maximum: three students and the bot already felt
    # crowded in the pilot (pangeachat/.github#977).
    discussion_room_capacity: int = 4
    # The facilitator bot is user_activity_notification_bot_user_id (above),
    # shared with the user-activity filter: it creates every discussion room
    # and is the only writer of its seats. Unset, the endpoint answers 503.
    # The choreographer's base URL (e.g. https://api.staging.pangea.chat),
    # asked whether the version a start page sends is one of the activity's
    # before a new room pins it. Unset, versions can't be checked and new
    # rooms follow the latest version (logged at startup).
    discussion_room_choreo_base_url: Optional[str] = None

    # --- limit_user_directory config ---
    limit_user_directory_public_attribute_search_path: Optional[str] = None
    limit_user_directory_whitelist_requester_id_patterns: List[str] = attr.Factory(list)
    limit_user_directory_whitelist_candidate_user_id_patterns: List[str] = attr.Factory(
        list
    )
    limit_user_directory_filter_search_if_missing_public_attribute: bool = True

    # --- register_email config ---
    register_email_requests_per_burst: int = 5
    register_email_burst_duration_seconds: int = 60

    # --- email_policy config ---
    # Refuse email addresses Pangea will not mail. Off switch only; the rule
    # itself is fixed by design.
    email_policy_enabled: bool = True

    # --- user_directory_search config ---
    user_directory_search_requests_per_burst: int = 10
    user_directory_search_burst_duration_seconds: int = 60

    # --- find_user_by_email config ---
    find_user_by_email_requests_per_burst: int = 10
    find_user_by_email_burst_duration_seconds: int = 60
    # Exact user IDs the per-caller limit does not apply to: a service account
    # whose job is to check a whole mailing list against accounts (the
    # engagement runner's bot). Still server-admin only.
    find_user_by_email_rate_limit_exempt_user_ids: List[str] = attr.Factory(list)

    # --- remove_email_pusher config ---
    remove_email_pusher_requests_per_burst: int = 10
    remove_email_pusher_burst_duration_seconds: int = 60

    # --- course_member_emails config ---
    # A course admin reads the sign-in email of each member of the course.
    # Off by default: turning it on is an owner decision (privacy).
    course_member_emails_enabled: bool = False
    course_member_emails_requests_per_burst: int = 20
    course_member_emails_burst_duration_seconds: int = 60

    # --- analytics_forward config ---
    # The dashboard's Matrix inputs pushed to admin-dash-api. None when the
    # block (ingest URL + shared secret) is not configured.
    analytics_forward: Optional[AnalyticsForwardConfig] = None

    # --- member_analytics_profiles config ---
    # A room member reads every joined member's analytics profile at once.
    member_analytics_profiles_requests_per_burst: int = 30
    member_analytics_profiles_burst_duration_seconds: int = 60

    # --- safety incidents config ---
    # Per-caller limits on the Safety page's report and read endpoints.
    safety_report_requests_per_burst: int = 30
    safety_report_burst_duration_seconds: int = 60
    safety_incidents_requests_per_burst: int = 60
    safety_incidents_burst_duration_seconds: int = 60

    # --- student_invitations config ---
    # Per-route (requests per burst, burst seconds), keyed by route name; see
    # student_invitations/rate_limits.py for the routes and their defaults.
    student_invitation_rate_limits: Mapping[str, Tuple[int, int]] = attr.Factory(dict)

    # --- invite_by_email config ---
    invite_by_email_requests_per_burst: int = 5
    invite_by_email_burst_duration_seconds: int = 60
    app_base_url: str = "https://app.pangea.chat"
    # admin-dash, where an instructor's Canvas launch completes the course
    # connect (`<admin_dash_base_url>/canvas-connect`).
    admin_dash_base_url: str = "https://admin.pangea.chat"

    # --- send_push config ---
    send_push_requests_per_burst: int = 10
    send_push_burst_duration_seconds: int = 1
    send_push_sygnal_url: Optional[str] = None
    # Other Sygnal URLs a device's pusher may name and be pushed through.
    send_push_allowed_sygnal_urls: List[str] = attr.Factory(list)

    # --- notice_delivery config ---
    # Email is the fallback channel for notices when a person has no push
    # device. Off by default: turning it on is a rollout decision (deploy-note).
    notice_email_enabled: bool = False
    # Serve the missed-message email's unsubscribe link (Synapse's own path) with
    # a confirm page that records the refusal. Off by default: replacing a
    # Synapse page is a rollout decision (deploy-note).
    notice_missed_message_unsubscribe_enabled: bool = False
    # Install the per-user push rule that keeps Synapse's own mailer and
    # rule-driven push off p.room.notice events (the bot delivers those itself).
    # Turning it off stops new installs; rules already installed stay.
    notice_suppress_notice_push_rules: bool = True
    # HMAC key for unsubscribe and click links; falls back to the homeserver's
    # macaroon secret when unset.
    notice_token_secret: Optional[str] = None
    # How long an emailed link works: past CAN-SPAM's 30 days and CASL's 60.
    notice_token_ttl_days: int = 90
    # Shown in the email footer; a CAN-SPAM requirement for marketing-classified
    # categories, harmless on the rest. Required once notice_email_enabled is on.
    notice_email_postal_address: Optional[str] = None
    # Per client address, on the signed-out unsubscribe pages and on click links
    # that fail verification (a valid click link is not limited).
    notice_public_requests_per_burst: int = 30
    notice_public_burst_duration_seconds: int = 60
    # Per calling admin, each admin endpoint counted on its own (prepare, deliver,
    # unsubscribe-link mint); none spends the send_push allowance.
    notice_admin_requests_per_minute: int = 600
    notice_admin_burst: int = 100
    # Hosts an `external` notice destination may link to; re-checked when the
    # link is clicked, so removing a host retires links already sent.
    notice_external_link_hosts: List[str] = attr.Factory(
        lambda: list(DEFAULT_NOTICE_EXTERNAL_LINK_HOSTS)
    )
    # The bot that sends the open-session notice. Unset, no notice is
    # scheduled: turning it on is a rollout decision (deploy-note).
    open_session_notice_bot_user_id: Optional[str] = None

    # --- quest_courses config ---
    # The bot, left out of a course's joined members because it is not a
    # person in the course. Unset, nobody is left out (logged at startup).
    quest_courses_bot_user_id: Optional[str] = None

    # --- delayed_push config ---
    delayed_push_enabled: bool = False
    delayed_push_delay_ms: int = 60_000
    delayed_push_max_delay_ms: int = 600_000
    delayed_push_require_synapse_version: str = AUDITED_SYNAPSE_VERSION

    # --- name_checks config (client#10023) ---
    # Off until configured. The limits wait on moderation's owner; see
    # name_checks/rule.py.
    name_checks_enabled: bool = False
    name_checks_require_synapse_version: str = NAME_CHECKS_AUDITED_SYNAPSE_VERSION
    name_checks_refuse_on_full_word_list: bool = True
    name_checks_record_self_harm_incidents: bool = False
    name_checks_score_limits: Mapping[str, float] = attr.Factory(
        lambda: dict(NAME_CHECKS_DEFAULT_SCORE_LIMITS)
    )
    name_checks_request_timeout_seconds: float = NAME_CHECKS_DEFAULT_TIMEOUT_SECONDS
    name_checks_names_check_timeout_seconds: float = (
        NAME_CHECKS_DEFAULT_NAMES_CHECK_TIMEOUT_SECONDS
    )

    # --- support_bot config (pangeachat/.github#1197) ---
    # The Support account. The bot answers its direct chats, as it. Unset, the
    # bot is off: turning it on is a rollout decision (deploy-note). Uses
    # moderation's choreo_base_url and choreo_access_token.
    support_bot_user_id: Optional[str] = None
    # The team's shared account, which Support invites to a chat that needs a
    # person. Unset, nobody is invited.
    support_bot_team_user_id: Optional[str] = None
    # Given to a user when the bot has no answer or the team was not reached.
    support_bot_email: str = "support@pangea.chat"
    # Replies in one chat in 24 hours: each is a paid model call.
    support_bot_daily_reply_limit: int = 40
    # Over the reply limit, the user's messages in 24 hours that are still read.
    support_bot_daily_message_limit: int = 80
    # After a reply that suggests a next step, how long the bot suggests none.
    support_bot_suggestion_gap_minutes: int = 1440

    # --- blocked_join_gate config ---
    # Refuse knocks/joins from users every room admin has blocked. Off switch
    # only; the rule itself is fixed by design.
    blocked_join_gate_enabled: bool = True

    # --- protected courses (#799) ---
    # Only a verified educator makes a course Protected, asked of the CMS
    # (student_invitations/verified_educators.py). The ``protected_courses_enabled``
    # key that stood in for that check is retired: an old config naming it
    # still boots, since unknown top-level keys are ignored.
    # Accounts a managed student can always message and call: Pangea's bot
    # and support.
    protected_courses_always_reachable: List[str] = attr.Factory(list)

    # --- course_default_chats config ---
    # Keeps a space's default chats complete (every member joined, space
    # admins as chat admins) and serves the repair endpoint. The off switch
    # exists so a bad rollout can be stopped from Ansible without a deploy.
    course_default_chats_enabled: bool = True

    # --- course_session_admins config ---
    # Joins a course's admins to each new activity session linked into the
    # course, hidden and muted in their app. Off switch only, for a bad rollout.
    course_session_admins_enabled: bool = True

    # --- moderation config (server-side, trust-and-safety) ---
    # Both tiers ship dark: nothing runs until an operator enables a tier.
    moderation_tier1_enabled: bool = False
    # Regions whose NATIONAL phone formats are matched bare (international
    # +CC formats match regardless).
    moderation_tier1_phone_regions: List[str] = attr.Factory(lambda: ["US"])
    moderation_tier2_enabled: bool = False
    # Choreographer base URL (e.g. https://api.staging.pangea.chat) and the
    # Matrix access token of the moderation service account — /choreo/moderate
    # accepts any valid token on this homeserver.
    moderation_choreo_base_url: Optional[str] = None
    moderation_choreo_access_token: Optional[str] = None
    # Senders never moderated — set the bot users here: bot content is
    # already governed upstream, and Tier 2 redacting the bot's own replies
    # would fight the orchestrator. Glob patterns over the full Matrix ID
    # ('*' and '?'), matched whole-string; see moderation/exempt.py for why
    # this is not a regular expression.
    moderation_exempt_user_id_globs: List[str] = attr.Factory(list)
    moderation_redaction_reason_prefix: str = "Removed by Pangea content moderation"
    # What a learner is told when Tier 1 refuses their message, keyed by rule
    # identifier. `None` means "the built-in wording", and the wording itself
    # lives in moderation/refusal.py rather than here: importing it into this
    # file would pull the whole moderation package into an import this module
    # is upstream of. See that file for the sentences, for why each names the
    # rule and never the match, and for what an operator's override is
    # validated against at parse time.
    moderation_tier1_refusal_messages: Optional[Mapping[str, str]] = None
    # How confident the provider has to be, per category, before Tier 2
    # redacts. `None` means the built-in table, which lives in
    # moderation/severity.py for the same import reason as the wording above.
    # A self-harm category cannot be given one: that disposition is preserve
    # at any score, and the key is refused rather than accepted and inert.
    moderation_tier2_category_thresholds: Optional[Mapping[str, float]] = None
    # Whether Tier 2 checks rooms carrying an activity-plan state event.
    #
    # Default TRUE, and the default is the whole point of the setting. Tier 2
    # used to return early on those rooms because the conversation
    # orchestrator was understood to moderate activity sessions itself. It
    # does not: on `2-step-choreographer@origin/main` the orchestrator's
    # `flag` field is documented "always null: moderation left the LLM layer
    # in the reset", `ModerationFlag` is defined and never constructed
    # anywhere in that repository, and the only route to `/choreo/moderate`
    # is the standalone moderator router this module calls. Activity sessions
    # - the core product surface - were therefore moderated by nothing.
    #
    # It is a setting rather than a deletion so that an operator can restore
    # the skip in minutes if the orchestrator's moderation ever comes back,
    # without a release: running both would double-redact and double-spend.
    moderation_tier2_moderate_activity_rooms: bool = True
    # --- Tier 2 transport and concurrency ---
    # `on_new_event` is awaited inline by the notifier for every event on the
    # homeserver, so Tier 2 is a bounded queue drained by a fixed pool rather
    # than one background process per message.
    #
    # The numbers are derived, not chosen. Target load is 1,000 concurrent
    # students at one message per 30 seconds - about 33 messages/second. A
    # provider call costs about 2 seconds whether it carries one text or
    # thirty-two, so batching is what turns latency into throughput: at
    # `tier2_max_batch` 32 a worker clears 32 messages per call, and flagged
    # items cost one extra single-text confirmation each (see
    # `moderation.dispatch`). With a 5% flag rate one worker clears
    # 32/(2*(1+32*0.05)) = 6.2 messages/second, so EIGHT workers clear about
    # 49/second by that arithmetic and about 47/second when actually driven
    # (`tests/test_moderation_load.py`) - roughly 1.4x the target.
    #
    # Eight is a deliberate first-rollout choice, not the ceiling. A worker is
    # a coroutine on the existing reactor, not a process, so the count costs
    # no infrastructure either way; what it bounds is how many provider calls
    # are in flight at once. Eight keeps that pressure modest while Tier 2 is
    # new. Sixteen measures at 94/second - roughly 3x the target - and is the
    # documented next step.
    #
    # RAISE TO SIXTEEN when any of these is observed, because capacity
    # degrades on the FLAG rate rather than the message rate:
    #   - `pangea_moderation_tier2_screen_total{verdict="flagged"}` shows a
    #     flag rate above 5%. At 10% eight workers clear about 30/second,
    #     which is BELOW the 33/second target; sixteen still clear about 61.
    #   - any sustained `queue_full` drop, or mean queue depth above 25%.
    #   - sustained screened rate above 25/second.
    # The flag rate is currently an ESTIMATE. It has never been measured on
    # real traffic, and it is the input this sizing is most sensitive to.
    #
    # The queue is one message from every modelled student: a classroom
    # burst - a teacher saying "everyone answer now" - is the realistic worst
    # case, and 1,024 absorbs it in full instead of dropping most of it. It is
    # also about 31 seconds of buffer at the sustained target rate, against
    # the 1.2 seconds the previous 40 gave. Memory is bounded by the Matrix
    # 64 KB event cap: 1,024 queued jobs are at most ~64 MB of held text.
    moderation_tier2_workers: int = 8
    moderation_tier2_queue_size: int = 1024
    # How many queued messages one provider call may carry, and how long a
    # worker may linger to fill a batch.
    #
    # The linger is 20 ms against a measured ~45 ms local (non-provider) path,
    # so a batched message can never wait longer than about half the work it
    # was already going to do, and it is 1% of the ~2 s provider call. It is
    # also skipped outright whenever any other worker is parked and idle -
    # then an arrival is picked up immediately and waiting could only add
    # latency - so a lone message in an unloaded system is never delayed at
    # all. See `Tier2Dispatcher._collect`.
    moderation_tier2_max_batch: int = 32
    # The other half of the peer's batch contract, and the half that was
    # missing. `/choreo/moderate` refuses a batch whose texts total more than
    # 40,000 characters - measured stripped and truncated at its own
    # 10,000-character per-item cap - with an HTTP 422, the same status an
    # un-upgraded deployment answers. 32 items at up to 10,000 characters each
    # is 320,000, eight times the cap, so the item count alone was never the
    # contract: the cap works out to a 1,250-character average per message,
    # which ordinary chat clears easily.
    #
    # It is a setting rather than a constant so it can track a peer that moves
    # without a release of this module. Raising it past the peer's own cap
    # does not buy throughput - it buys refused requests.
    moderation_tier2_max_batch_chars: int = 40_000
    moderation_tier2_batch_max_wait_seconds: float = 0.02
    # Covers the WHOLE exchange - connect, headers and body. The body half is
    # the one that had no bound at all.
    moderation_tier2_request_timeout_seconds: float = 15.0
    # Consecutive failures that open the circuit breaker, and how long it
    # stays open before admitting one probe. The cooldown doubles on a failed
    # probe up to the maximum, so a provider that is down for an hour is
    # probed a handful of times rather than a hundred.
    moderation_tier2_breaker_failure_threshold: int = 5
    moderation_tier2_breaker_cooldown_seconds: float = 30.0
    moderation_tier2_breaker_max_cooldown_seconds: float = 300.0
    # How long a clean shutdown waits for checks already in flight before
    # abandoning and counting them.
    moderation_tier2_drain_timeout_seconds: float = 10.0
    # How often the supervisor looks for a worker that died.
    moderation_tier2_supervisor_interval_seconds: float = 30.0

    # --- lti (LTI 1.3 tool core) ---
    # Built from the module config's `lti` block, whose private key Ansible
    # fills from Secrets Manager. None when the block is absent or unusable:
    # then the LTI endpoints are not registered, and `lti_config_error` says
    # why (never the key itself).
    lti: Optional["LtiSettings"] = None
    lti_config_error: Optional[str] = None
