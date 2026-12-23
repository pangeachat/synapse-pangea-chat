---
applyTo: "synapse_pangea_chat/grant_instructor_analytics_access/**,synapse_pangea_chat/course_share/**,synapse_pangea_chat/__init__.py,tests/test_grant_instructor_analytics_access_e2e.py,tests/test_course_share_e2e.py"
---

# Sharing Analytics With a Course — Synapse Module

A student shares their analytics with a course, and the server keeps that course's admins in the student's analytics room. The product rules are in [course analytics access](../../../.github/.github/instructions/course-analytics-access.instructions.md).

## The share

A share is a `pangea.course_share` state event in the student's own analytics room, one per course. It counts only when the student's account sent it, and the server writes it as them, so an educator cannot make one.

It is written when the student joins a course that requires analytics access, taps Allow on a request, or starts being managed by a Protected course.

It ends when the student leaves the course themselves, or when the course is deleted. Graduating from a Protected course ends it too, unless the student had tapped Allow. A teacher removing the student leaves the share as it is.

## A request

A course's admin asks a student for their analytics in that course. The same record names everyone who asked, and until the student answers it lets nobody in.

- **One course at a time.** Asking for one course neither needs nor changes what the student shares with another, so an admin who already sees the student elsewhere can still ask.
- **Allow and Deny answer everyone who asked for that course**, and touch no other course. Deny leaves whoever is in the room there.
- **It counts while someone who asked is still an admin of the course** and the student is in it, so nobody has to clear it.
- **A teacher the student has blocked** gets the same refusal as someone who is not an admin, so nothing tells them ([blocked join gate](blocked-join-gate.instructions.md)).
- **Older apps show only knocks**, so the server also knocks for the teacher, naming the course, where it can. An older app's Deny clears the request too.

## Who it lets in

- **Every admin of the course**, whenever they became one. Someone below admin who asked is let in by name, until they leave the course.
- **An admin who leaves, is removed or is made a Member is taken out**, unless another course they are an admin of shares the same student.
- One worker follows changes of membership, role and share in order, and picks up where it stopped after a restart, so a class of 120 is finished even if the server restarts halfway.
- An older room has no share written down. The first change that touches it writes the missing ones from who is in the room today, so no admin loses a student they already had.

## The endpoints

`POST /_synapse/client/pangea/v1/request_analytics_access` is the admin's request, and `deny_analytics_access` the student's Deny. Both can be repeated safely.

`grant_instructor_analytics_access` is the share.

Always called by the student, for their own analytics room, and always gated on evidence that they agreed. A request uses one of two gates:

| Gate | The evidence | Sent when |
|---|---|---|
| **Course setting** | The course requires analytics access to join, so joining was the agreement | The student joins such a course, or makes a new analytics room while in one |
| **Request** | The named instructor asked for this course, and the student tapped Allow | The student allows a request |

- **Auth**: the student's Matrix access token.
- **Request**: `{ "mx_course_id", "mx_analytics_room_id" }`, both Matrix room IDs. Adding `"mx_instructor_id"`, whose request the student just allowed, selects the request gate.
- **Checked in every request**: the ids are valid (400); the caller is in the course, the room is an analytics room and the caller created it (403).
- **Checked per gate**: the course's `pangea.course_settings` has `require_analytics_access: true`, or the instructor asked for this course, on its record or with a knock that names it (403). Denying clears both, so a denied request cannot be granted.
- **Answer**: the share is saved before the answer goes out, and the admins join within seconds after it. `instructors_joined` lists who the share lets in, each `joined` or `already_joined`; `errors` lists a named instructor who is not in the course.

An admin is not asked to share their own practice: joining as an admin starts no share, and a request about an admin of the course is refused.

## What it leaves out

- Finding the analytics room or matching its language: the app passes the room it made or found.
- Writing the course setting: the app does that directly.
- Students who joined before the setting was turned on: the pangea-bot script `run_grant_instructor_analytics_access.py` remains for them.
- Bots, and educators from other homeservers.
- Notifying an educator: their invitations follow [analytics room push suppression](analytics-room-push-suppression.instructions.md).
