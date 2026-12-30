---
description: "Room preview endpoint contract for configured state events, response shape, current-state reads, and cache-safe behavior."
applyTo: "synapse_pangea_chat/room_preview/**,synapse_pangea_chat/__init__.py,tests/test_room_preview_e2e.py"
---

# Room Preview

- `room_preview_state_event_types` is config-driven. Do not expose optional state event types such as `pangea.activity_summary` when deploy config omits them.
- Response shape is `room_id -> event_type -> state_key -> full event JSON`. Convert only empty Matrix state keys to `default`; preserve non-empty keys such as language codes.
- Return all current state keys for each configured event type. Do not select a preferred language, collapse keys, or alias non-empty keys to `default`.
- Fetch preview state from `current_state_events` joined to `event_json`, not historical `events`/`state_events` ordered by timestamp.
- Keep `m.room.join_rules` filtering narrow: only `content.join_rule` is exposed; privacy-sensitive fields such as `allow` stay stripped.
- `pangea.activity_plan` is cut down to exactly six keys, the same way join-rules is filtered: `activity_id`, `version_id`, `source_course_id`, `play_level`, `goal_xp` (the XP one goal pays) and `can_do_id` (the Can-Do the session counts toward). This keeps activity body, goals, and media out of a preview that any signed-in user can read. (`version_id` is the opaque content-signature string, not an int — see the activities doc.)
- `pangea.activity_roles` is a map keyed by role id, each entry carrying `user_id`/`finished_at`/`archived_at`. That shape is a cross-surface contract: preview membership, the client's session-finished check, and the rating "played" guard all read it, so changing the keys breaks all three.
- A course's own Can-Do list, `pangea.course_missions`, is returned whatever the deploy config lists, so a learner who has not joined the course sees the list its members see ([pangeachat/client#9848](https://github.com/pangeachat/client/issues/9848)). Any signed-in user can read it, so it keeps only `version`, `revision` and each Can-Do's `lo_id`, `activity_ids` and `note`; everything else, such as due dates, the time zone and hidden or removed activities, stays out. A list the app ignores for members comes back with empty content, which the app reads as no list: one with a field the app refuses, a left-out field included.
- `pangea.teacher_mode` is returned the same way, with only `pinned_activities_by_objective`: the pins a course without its own list shows.
- A room no new member can join carries `closed_to_new_members: true` beside its state, so the app can stop offering a join that can only fail ([pangeachat/client#10330](https://github.com/pangeachat/client/issues/10330)). That is a room whose join rule is `restricted` or `knock_restricted`, that is not a finished session, and where nobody in it may invite. The mark is the same whoever asks: a member is already in, and someone holding an invite can still accept it. Every other room's preview leaves the key out.
