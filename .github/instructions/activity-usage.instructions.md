---
applyTo: "synapse_pangea_chat/activity_usage/**"
description: "The three reads that tell the CMS how each activity is used: whether any session room names it, and its play and completion totals across every session on the server."
---

# Activity usage (Synapse)

**Intended — not yet implemented** ([admin-dash-api#595](https://github.com/pangeachat/admin-dash-api/issues/595), [cms#697](https://github.com/pangeachat/cms/issues/697)).

## Purpose

Before deleting an activity, the CMS must know whether any session still names it. To rank activities on the CMS Review page, the team needs to know how often learners play and finish each one, and how they do. This module gives the CMS three reads over every session room on the server, with or without a course link. How the CMS uses them is the CMS [activity usage](https://github.com/pangeachat/cms/blob/main/.github/instructions/activity-usage.instructions.md) doc.

## Who may call

Only a server admin may call these reads, because they read rooms the caller is not in. They return activity ids, counts, sums and times. They never return a Matrix id, a room id, a room name or a message. The bot is never counted as a learner.

## What is counted

A session room is any room whose `pangea.activity_plan` names an `activity_id`. Everything below is read from the room's current state, so a later change replaces an earlier one. A room everyone has left counts with its last state until it is purged.

- **Sessions started:** session rooms where at least one learner holds a seat in `pangea.activity_roles`.
- **Learners finished:** seats with a `finished_at` time.
- **Completions:** seats with both a `finished_at` and an `archived_at` time, that is, finished and saved. A completion counts once per learner per session, by the same rule in roleplays and discussions. Choosing "Wait, I'm not done" clears the finished time (in a discussion, both times), so the completion drops out on the next read.
- **Distinct learners:** how many different learners have a completion of the activity. The CMS uses this for its minimum before averages show.
- **Courses:** how many different `source_course_id` values the activity's session plans carry.
- **Last played:** the newest change to a seat in any of the activity's sessions.
- **Summary XP and vocabulary words:** for each completion, from the learner's end-of-session card in `pangea.activity_summary`. The learner's own slot (`analytics:<their Matrix id>`) wins over the room's shared `analytics` slot. XP is the total XP of the words and grammar the learner used. Vocabulary words is the number of different vocabulary words they used, as the card counts them. The read returns both sums and the number of completions that have a card, so an average divides only by completions that could be measured.

## Read by activity: is it in use?

This read takes one activity id and returns how many session rooms name it, finished or not, with or without a learner. The CMS delete check calls it when deleting. It answers from the server's current state, so a session started a minute ago counts. A failed read says so, and the CMS then refuses the delete.

## Finding an activity's rooms

Synapse cannot find rooms by the activity their plan names, so the module keeps its own list. Before every read, it updates the list from Synapse's record of state changes. When that record no longer reaches back far enough, it rebuilds the list from every room's plan.

## Read of changes since a cursor: the totals

This read returns, for every activity whose sessions changed after the caller's cursor, that activity's whole current totals, with the cursor to send next time. Whole totals let an undone completion come out right.

The changes come from Synapse's record of room state changes, and the cursor follows the [quest courses](quest-courses.instructions.md#space-changes-from-a-cursor) rules: it is the point up to which Synapse has finished writing that record; the same cursor returns the same activities again; and a cursor sent to another server is refused. A caller with no cursor, or one older than the record Synapse keeps, gets no totals: it is told to start over, with the current cursor.

## Full read: every activity, page by page

Starting over uses this read: every activity's whole totals, a page at a time in `activity_id` order. The caller reads every page, then follows changes from the cursor it was given. The first full read is also the backfill.

The CMS also runs it nightly and drops any activity it did not return. A purged session room leaves no change to follow, so this is how its counts leave the CMS.

## Not covered

A redacted plan, roles or summary event does not appear as a change. These events are not redacted in normal use.

## Open questions

- Translation rows share their original's `activity_id`, so every total covers all the languages an activity is played in. This is assumed, not confirmed.
- What first building the list costs on production; it is measured only locally.
- Whether a room where no learner ever held a seat should count as a session started. As written it does not, though it still counts as in use for the delete check.
