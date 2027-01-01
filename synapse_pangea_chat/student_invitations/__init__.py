"""Student invitations, the claim, pending approvals and managed accounts
(CONTRACTS C2 T1-T9, S1-S3, H1-H2).

``register_student_invitations`` registers every route and the leave/kick/ban
release callback, and returns the claim service ``ClaimByEmail`` runs at
sign-in and on every verified email addition.
"""

from typing import Any, Callable, Dict, Optional, Tuple

from synapse.module_api import ModuleApi
from twisted.web.resource import Resource

from synapse_pangea_chat.assign_room_membership import AssignRoomMembership
from synapse_pangea_chat.course_share import CourseShare, CourseShareFollower
from synapse_pangea_chat.course_share.requests import AnalyticsRequests
from synapse_pangea_chat.notice_delivery.rate_limit import SlidingWindowRateLimiter
from synapse_pangea_chat.student_invitations.accounts import Accounts
from synapse_pangea_chat.student_invitations.api import (
    PREFIX,
    InvitationOpenRoute,
    StudentInvitationHandlers,
    StudentInvitationRoute,
    StudentInvitationsRoot,
)
from synapse_pangea_chat.student_invitations.approvals import Approvals
from synapse_pangea_chat.student_invitations.claim import StudentClaims
from synapse_pangea_chat.student_invitations.controls import Controls
from synapse_pangea_chat.student_invitations.graduation import Graduation
from synapse_pangea_chat.student_invitations.invite_email import InviteMailer
from synapse_pangea_chat.student_invitations.membership_callback import (
    MembershipRelease,
)
from synapse_pangea_chat.student_invitations.protected import (
    ManagedMembership,
    ProtectedRules,
)
from synapse_pangea_chat.student_invitations.protected_api import (
    ProtectedCourseHandlers,
)
from synapse_pangea_chat.student_invitations.rate_limits import limit_for
from synapse_pangea_chat.student_invitations.rooms import (
    ModuleCourseAdmins,
    ModuleCourseRooms,
)
from synapse_pangea_chat.student_invitations.scheduled_send import ScheduledInvites
from synapse_pangea_chat.student_invitations.store import StudentInvitationStore
from synapse_pangea_chat.student_invitations.suspended_message import (
    ROUTE as SUSPENDED_MESSAGE_ROUTE,
)
from synapse_pangea_chat.student_invitations.suspended_message import (
    SupportChat,
    SuspendedMessageRoute,
    SuspendedMessages,
    SynapseRoomReads,
    SynapseSender,
    support_accounts,
)
from synapse_pangea_chat.student_invitations.suspension import Suspensions
from synapse_pangea_chat.student_invitations.verified_educators import (
    VerifiedEducators,
)

__all__ = ["StudentInvitations", "register_student_invitations"]


class StudentInvitations:
    def __init__(
        self,
        store: StudentInvitationStore,
        claims: StudentClaims,
        mailer: InviteMailer,
        handlers: StudentInvitationHandlers,
        controls: Controls,
        course_share: CourseShare,
    ) -> None:
        self.store = store
        self.claims = claims
        self.mailer = mailer
        self.handlers = handlers
        self.controls = controls
        # What students share with their courses (``course_share``).
        self.course_share = course_share


def register_student_invitations(
    api: ModuleApi, config: Any, base: Optional[Resource] = None
) -> StudentInvitations:
    """``base`` is the resource that serves ``…/student_invitations`` itself
    (the course invite code read), which shares that path with these
    routes."""
    homeserver = api._hs
    store = StudentInvitationStore(homeserver)
    accounts = Accounts(api)
    admins = ModuleCourseAdmins(api)
    joiner = AssignRoomMembership(api, config)
    claims = StudentClaims(store, accounts, joiner, admins)
    controls = Controls(api, store, admins, config.protected_courses_always_reachable)
    rooms = ModuleCourseRooms(api)
    mailer = InviteMailer(api, config, rooms, accounts)
    handlers = StudentInvitationHandlers(
        store=store,
        claims=claims,
        approvals=Approvals(store, claims, accounts),
        accounts=accounts,
        admins=admins,
        rooms=rooms,
        mailer=mailer,
    )
    h = handlers
    suspensions = Suspensions(api, store, admins, controls)
    share = CourseShare(api, store, admins)
    graduation = Graduation(api, admins, store, suspensions, share)

    def started(room_id: str, user_id: str) -> None:
        # Management started by a join or a claim: a graduate gets back what
        # graduation took, and the student shares their analytics.
        graduation.regained(room_id, user_id)
        share.managed_later(room_id, user_id)

    claims.regained = started
    p = ProtectedCourseHandlers(
        api,
        store,
        admins,
        accounts,
        claims.unmanaged,
        VerifiedEducators(api, config).is_verified,
        controls,
        graduation,
        share=share.managed_later,
        suspensions=suspensions,
    )
    requests = AnalyticsRequests(admins, share)
    routes: Dict[str, Tuple[str, str, str, Callable[..., Any]]] = {
        # route name: (path, method, kind, handler)
        "student_invitations_add": (
            "student_invitations/add",
            "POST",
            "teacher",
            h.add,
        ),
        "student_invitations_send": (
            "student_invitations/send",
            "POST",
            "teacher",
            h.send,
        ),
        "student_invitations_schedule": (
            "student_invitations/schedule",
            "POST",
            "teacher",
            h.schedule,
        ),
        "student_invitations_list": (
            "student_invitations/list",
            "GET",
            "teacher",
            h.list,
        ),
        "student_invitations_revoke": (
            "student_invitations/revoke",
            "POST",
            "teacher",
            h.revoke,
        ),
        "student_invitations_pending_approvals": (
            "student_invitations/pending_approvals",
            "GET",
            "teacher",
            h.pending_approvals,
        ),
        "student_invitations_decide": (
            "student_invitations/decide",
            "POST",
            "teacher",
            h.decide,
        ),
        "student_invitations_approve_all": (
            "student_invitations/approve_all",
            "POST",
            "teacher",
            h.approve_all,
        ),
        "student_invitations_invite_member": (
            "student_invitations/invite_member",
            "POST",
            "teacher",
            h.invite_member,
        ),
        "student_invitations_live": (
            "student_invitations/live",
            "GET",
            "teacher",
            h.live,
        ),
        "student_invitations_events": (
            "student_invitations/events",
            "GET",
            "teacher",
            h.events,
        ),
        "student_invitations_managed_events": (
            "student_invitations/managed_events",
            "GET",
            "teacher",
            h.managed_events,
        ),
        "student_invitations_mine_joined": (
            "student_invitations/mine/joined",
            "GET",
            "student",
            h.mine_joined,
        ),
        "student_invitations_hint": (
            "student_invitations/hint",
            "GET",
            "public",
            h.hint,
        ),
        # Protected courses (#799, protected_api.py).
        "course_management": ("course_management/set", "POST", "teacher", p.set),
        "course_management_members": (
            "course_management/members",
            "GET",
            "teacher",
            p.members,
        ),
        "course_management_left_unseen": (
            "course_management/left_unseen",
            "GET",
            "teacher",
            p.left_unseen,
        ),
        "course_management_mine": (
            "course_management/mine",
            "GET",
            "student",
            p.mine,
        ),
        "course_management_verified": (
            "course_management/verified",
            "GET",
            "student",
            p.verified,
        ),
        "course_management_graduate": (
            "course_management/graduate",
            "POST",
            "teacher",
            p.graduate,
        ),
        "course_management_graduation_seen": (
            "course_management/graduation_seen",
            "POST",
            "student",
            p.graduation_seen,
        ),
        "course_management_protected_seen": (
            "course_management/protected_seen",
            "POST",
            "student",
            p.protected_seen,
        ),
        "course_management_move": (
            "course_management/move",
            "POST",
            "student",
            p.move,
        ),
        # Account suspension (#1054, suspension.py).
        "course_management_suspend": (
            "course_management/suspend",
            "POST",
            "teacher",
            suspensions.set,
        ),
        "course_management_suspension": (
            "course_management/suspension",
            "GET",
            "student",
            suspensions.mine,
        ),
        # Asking for a student's analytics, per course (#491, course_share).
        "request_analytics_access": (
            "request_analytics_access",
            "POST",
            "teacher",
            requests.ask,
        ),
        "deny_analytics_access": (
            "deny_analytics_access",
            "POST",
            "student",
            requests.deny,
        ),
    }
    for name, (path, method, kind, handler) in routes.items():
        burst, seconds = limit_for(config.student_invitation_rate_limits, name)
        api.register_web_resource(
            path=PREFIX + path,
            resource=StudentInvitationRoute(
                homeserver,
                name,
                method,
                kind,
                handler,
                SlidingWindowRateLimiter(
                    requests_per_burst=burst, burst_duration_seconds=seconds
                ),
            ),
        )
    # A suspended student's plain text to a managing course's admin or
    # Pangea support (#1054, suspended_message.py). Its handler takes the
    # whole requester, so it is not in the table above.
    burst, seconds = limit_for(
        config.student_invitation_rate_limits, SUSPENDED_MESSAGE_ROUTE
    )
    support, team = config.support_bot_user_id, config.support_bot_team_user_id
    suspended_messages = SuspendedMessages(
        is_suspended=suspensions.is_suspended,
        managing=controls.managing,
        is_course_admin=admins.is_course_admin,
        support=support_accounts(config.protected_courses_always_reachable),
        rooms=SynapseRoomReads(api),
        sender=SynapseSender(api),
        support_chat=SupportChat(support, team) if support and team else None,
    )
    # Re-checks the room's shape at the moment Synapse authorises the send.
    api.register_third_party_rules_callbacks(
        check_event_allowed=suspended_messages.check_event_allowed
    )
    api.register_web_resource(
        path=PREFIX + "course_management/suspended_message",
        resource=SuspendedMessageRoute(
            homeserver,
            SUSPENDED_MESSAGE_ROUTE,
            "POST",
            "student",
            suspended_messages.send,
            SlidingWindowRateLimiter(
                requests_per_burst=burst, burst_duration_seconds=seconds
            ),
        ),
    )
    # S1 open: `student_invitations/{invitation_id}/open`. The fixed routes
    # above become children of this root, so only other segments reach it.
    burst, seconds = limit_for(
        config.student_invitation_rate_limits, "student_invitations_open"
    )
    api.register_web_resource(
        path=PREFIX + "student_invitations",
        resource=StudentInvitationsRoot(
            InvitationOpenRoute(
                homeserver,
                "student_invitations_open",
                "POST",
                "student",
                h.open,
                SlidingWindowRateLimiter(
                    requests_per_burst=burst, burst_duration_seconds=seconds
                ),
            ),
            base,
        ),
    )
    # Protected courses: the event and directory rules and the controls on
    # every process; the membership records once, on the main process (the
    # hook fires on every process that sees the event). The release on leave,
    # the claim on join and the managed rule on a power-level change write the
    # same rows, so they too run on the main process only: on every process at
    # once, all but one write failed serialization (SYNAPSE-F4). The main
    # process sees every event: those it persists, and the rest through
    # replication.
    ProtectedRules(api, store, admins)
    controls.register()
    suspensions.check()
    if api.worker_name is None:
        api.register_third_party_rules_callbacks(
            on_new_event=MembershipRelease(api, store, claims).on_new_event
        )
        joins = ManagedMembership(
            api,
            store,
            claims.unmanaged,
            started,
            share=share.managed_later,
        )
        api.register_third_party_rules_callbacks(on_new_event=joins.on_new_event)
        # One follower, for the whole server.
        CourseShareFollower(api, share)
    ScheduledInvites(api, store, rooms, mailer).start()
    return StudentInvitations(store, claims, mailer, handlers, controls, share)
