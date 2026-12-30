---
applyTo: "synapse_pangea_chat/analytics_forward/**,tests/test_analytics_forward*,tests/mock_analytics_ingest.py,tests/fixtures/analytics_forward/**"
description: "What the analytics forwarder sends to the teacher dashboard, from which rooms, and the guarantees it keeps."
---

# Analytics Forward — Synapse Module

Synapse sends the teacher dashboard's Matrix data to admin-dash-api as it happens, so a Refresh reads the dashboard's own database instead of asking Matrix with the teacher's login. This is what makes Refresh fast at scale. Staging only until reviewed; production is a separate decision.

## The experience

1. A teacher clicks Refresh. The pages show what has arrived, which is everything up to a few seconds before the click.
2. A student allows a teacher's analytics request. Every admin of the course is joined to the student's analytics room automatically, with no action from them.
3. Chat is never slowed or broken by this module, even when the dashboard is down.

## Decisions

- **Only the rooms the dashboard reads are sent:** student analytics rooms, course spaces, rooms a course links both ways, and activity session rooms a course lists as a child (older session rooms carry no parent link). Nothing from a DM or any other room. Reason: privacy. Re-decided by: Satvik.
- **Nothing is lost in normal operation:** an event counts as delivered only once the dashboard confirms it saved it; until then it is retried. Accepted gap: a room unlinked from its course while its events are still undelivered has them skipped. Re-decided by: engineer.
- **Delivery runs in the background at a steady pace,** so an outage or a backlog never slows Synapse. Re-decided by: engineer.
- **Refresh does not wait for delivery;** data arrives within seconds, so anything sent in the last few seconds shows on the next Refresh. Re-decided by: Satvik.
- **A new room arrives whole:** the batch that carries a room's `m.room.create` also carries the room's current state, so a read that lands in the middle of `createRoom` never leaves the dashboard holding a new course without its plan or name. Re-decided by: Satvik (admin-dash-api#504).
- **Safety incidents are sent too, DMs included, with their text.** Every incident write marks an outbox in the same transaction, and the next batch carries it, so the Safety page reads the dashboard's copy rather than Synapse with a teacher's login. The DM rule above is about events; an incident is the moderation record, shown only to the learner's course admins. A refused incident waits for the next start or the daily run, which also re-send everything changed since the last stored one, so a rollback or a lost mark repairs itself. Re-decided by: Satvik (admin-dash#300).
- **Profile changes are sent too.** Accepted gap: a crash at the moment of a profile change can lose that change until the student's next change or the nightly reconcile. Re-decided by: engineer.
- **An invitation from an older app is accepted only when** the student sent it, into their own analytics room, for a course the teacher runs, and no other student claims that room. When only one course fits, the student then shares with that course and all its admins are joined ([sharing analytics with a course](grant-instructor-analytics-access.instructions.md)); otherwise only the invited teacher is. A knock is never accepted; when in doubt, nobody is joined. Re-decided by: Satvik.
- **No on/off switch:** it runs where it is configured. Deploy order is the safety: admin-dash-api first, then this config. Re-decided by: engineer.
- **Out of scope:** federated rooms, old history loaded later, and deletions after delivery (the nightly reconcile handles these). Re-decided by: engineer.

## Open questions

- The opening says staging only, but Ansible has pinned the module in production since 2026-11-02. Owner to confirm production is live, then reword.
- Once this is live on staging, Refresh's two remaining Synapse reads (course members, pending invites) can be removed. Waits on Brord's review and deploy.
