"""A student shares their analytics with a COURSE (#482): one record per course
in the student's own analytics room, and one follower that keeps the course's
admins in the rooms that share with it."""

from synapse_pangea_chat.course_share.follower import CourseShareFollower
from synapse_pangea_chat.course_share.share import CourseShare

__all__ = ["CourseShare", "CourseShareFollower"]
