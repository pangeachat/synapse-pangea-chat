# https://spec.matrix.org/v1.11/client-server-api/#mroomjoin_rules
EVENT_TYPE_M_ROOM_JOIN_RULES = "m.room.join_rules"
JOIN_RULE_CONTENT_KEY = "join_rule"

# https://spec.matrix.org/v1.11/client-server-api/#mroommember
EVENT_TYPE_M_ROOM_MEMBER = "m.room.member"
MEMBERSHIP_CONTENT_KEY = "membership"  # existing membership content key
MEMBERSHIP_INVITE = "invite"  # existing membership value
MEMBERSHIP_JOIN = "join"  # existing membership value
MEMBERSHIP_LEAVE = "leave"  # existing membership value
MEMBERSHIP_BAN = "ban"  # existing membership value

# The app reads a course's Can-Do list only from a sender at this level now.
COURSE_ADMIN_POWER_LEVEL = 100

# DEFAULT STATE EVENT TO RETURN
PANGEA_COURSE_PLAN_STATE_EVENT_TYPE = "pangea.course_plan"
PANGEA_ACTIVITY_PLAN_STATE_EVENT_TYPE = "pangea.activity_plan"
PANGEA_ACTIVITY_ROLE_STATE_EVENT_TYPE = "pangea.activity_roles"
# Projected to its Protected flag, so the app can warn before a knock (#799).
PANGEA_COURSE_MANAGEMENT_STATE_EVENT_TYPE = "pangea.course_management"
# The course's own Can-Do list and its activity pins, each projected
# (course_list.py), so a learner who has not joined sees the course's list
# (pangeachat/client#9848).
PANGEA_COURSE_MISSIONS_STATE_EVENT_TYPE = "pangea.course_missions"
PANGEA_TEACHER_MODE_STATE_EVENT_TYPE = "pangea.teacher_mode"
