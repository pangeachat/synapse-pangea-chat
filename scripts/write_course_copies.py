#!/usr/bin/env python3
"""Give each course space with no Can-Do list of its own one, built from its quest.

Courses got their own Can-Do list (``pangea.course_missions``) at creation from
mid-October 2026; a space made before that, or one whose creation read failed,
has none, and the dashboard refuses such a course (admin-dash-api#472). For
each one, this sends set_course_plan with the space's own quest as both the
current and the new quest and its current name and topic, so the endpoint only
builds the list (set_course_plan.py module docstring, step 3).

A space whose record the app does not read as a list counts as having none,
by the released app's rule (client v5.1.0+1 ``course_missions_event.dart``,
``courseMissions`` and ``CourseMissionsEvent.tryParse``): an empty record
(``{}``, which the app writes when a plan changes with no snapshot at hand), a
malformed one, or one sent by someone below power level 100 now. Those spaces
show their quest live, as one with no record does. Their record is replaced
through ``replace_copy_event_id``, so a list a teacher publishes after the read
is never overwritten. A record with ``missions: []`` is a valid list and is
left alone. The report lists spaces with no record apart from spaces with an
unread one, by reason. A commit reads each written space back and checks the
app now reads a list. It prints, and with ``--undo-out FILE`` appends, one
line per replaced record, commented out: ``--undo`` cannot put back what the
app showed. The server restores a record as a course admin at a new revision,
so a record sent below power level 100, or malformed only in its revision,
would come back as a list the app reads, which it never did; an empty one the
server refuses. The line keeps the ids for a person to look at.

    MATRIX_ADMIN_TOKEN=... python scripts/write_course_copies.py \\
        --homeserver https://matrix.staging.pangea.chat            # dry run
    MATRIX_ADMIN_TOKEN=... python scripts/write_course_copies.py \\
        --homeserver https://matrix.staging.pangea.chat --commit \\
        --undo-out undo.txt

With ``--rooms FILE`` it instead replaces the lists named in the file, one
per line as ``<room id> <list event id>`` (``#`` starts a comment): the lists
the builder made from the newest 200 library rows only, before it read a
quest's selected activities by id (pangeachat/.github#832). Each goes through
set_course_plan's ``replace_copy_event_id``, so a room whose list is no longer
that event (a teacher published since) is refused and left alone. The dry run
prints, per room, the activities in the current list, in the rebuilt one, and
the current ones outside the quest's selection.

    MATRIX_ADMIN_TOKEN=... python scripts/write_course_copies.py \\
        --homeserver https://matrix.staging.pangea.chat --rooms rebuild.txt

A list Content Studio published (a field the builder never writes: a time
zone, a due date, removals) is refused and reported, unless the room is named
with ``--allow-teacher-list <room id>``.

``--keep-progress`` follows a quest whose choices were trimmed without
costing anyone: each Can-Do shows the quest's chosen activities, every id the
list named that is no longer shown moves to ``removed_activity_ids`` (hidden,
still credited), and due dates, notes, the time zone and the course's own
Can-Dos stay (set_course_plan/merge_can_do_list.py). Hidden or unlisted old
ids are credited the same way; a Can-Do the quest lists nothing for is kept as
it is and printed as EMPTY. The dry run prints, per room, activities shown
before (as the app lists them today) and after, moved to removed, and Can-Dos
showing nothing before and after; per Can-Do, what changes; and what is lost.
"nothing lost" is the server's comparison of the two lists, and a list that
would lose anything is refused, not written. A commit prints, and with
``--undo-out FILE`` appends, one undo line per room written:
``<room id> <new list event id> <replaced list event id>``.

    MATRIX_ADMIN_TOKEN=... python scripts/write_course_copies.py \\
        --homeserver https://matrix.staging.pangea.chat --rooms trimmed.txt \\
        --keep-progress [--commit --undo-out undo.txt]

``--undo FILE`` writes each room's earlier list back as a new revision, only
while the room still holds the list its line names:

    MATRIX_ADMIN_TOKEN=... python scripts/write_course_copies.py \\
        --homeserver https://matrix.staging.pangea.chat --undo undo.txt [--commit]

Production needs ``--confirm-production`` on every run, dry runs included.

``MATRIX_ADMIN_TOKEN`` is a server admin's access token, supplied out-of-band
(org ``access-controls.instructions.md``). It is never printed. The run prints
room and quest ids only, exits 1 when any space needs a look (unreadable,
refused, or no list could be built), and is safe to send again.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import IO, AbstractSet, Any, Dict, Iterator, List, Optional, Tuple

ADMIN_ROOMS_PATH = "/_synapse/admin/v1/rooms"
SET_COURSE_PLAN_PATH = "/_synapse/client/pangea/v1/set_course_plan"
COURSE_PLAN_TYPES = ("pangea.course_plan",)
PLAN_ID_KEYS = ("uuid", "course_plan_id")
COURSE_MISSIONS_TYPE = "pangea.course_missions"
SPACE_ROOM_TYPE = "m.space"
PAGE_SIZE = 500
MAX_PAGES = 1000
PAUSE_SECONDS = 0.05
PRODUCTION_HOST = "matrix.pangea.chat"
# The app reads a list only from a course admin (SpaceConstants.powerLevelOfAdmin).
COURSE_ADMIN_POWER = 100
# What the Matrix SDK gives a creator in room version 12 and later.
CREATOR_POWER = 2**53 - 1
MAX_NOTE_LENGTH = 280

# How the app reads a space's pangea.course_missions record.
NO_RECORD = "no record"
EMPTY = "empty ({})"
NOT_ADMIN = "sent below power level 100"
MALFORMED = "malformed"
VALID = "valid"
UNREAD_KINDS = (EMPTY, MALFORMED, NOT_ADMIN)

# CourseMissionsEvent._hasUtcOffset, then DateTime.parse's own format (Dart
# SDK core/date_time.dart), which tryParse needs as well. ``\Z``: Dart's ``$``
# never matches before a final newline.
_HAS_UTC_OFFSET = re.compile(r"T.*(Z|[+-]\d{2}:?\d{2})\Z", re.ASCII)
_DART_DATE_TIME = re.compile(
    r"^([+-]?\d{4,6})-?(\d\d)-?(\d\d)"
    r"(?:[ T](\d\d)(?::?(\d\d)(?::?(\d\d)(?:[.,](\d+))?)?)?"
    r"( ?[zZ]| ?([-+])(\d\d)(?::?(\d\d))?)?)?\Z",
    re.ASCII,
)


def _call(
    url: str, token: str, body: Optional[Dict[str, Any]] = None
) -> Tuple[int, Any]:
    """The HTTP status and JSON answer; an error status is an answer too."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method="POST" if body else "GET")
    request.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            status, raw = response.status, response.read()
    # silent-ok: an error status is returned with its body, and every caller reports it
    except urllib.error.HTTPError as e:
        with e:
            status, raw = e.code, e.read()
    try:
        return status, json.loads(raw.decode("utf-8", "replace"))
    # silent-ok: a body that is not JSON is returned as the error text, with its status
    except ValueError:
        return status, {"error": raw.decode("utf-8", "replace")[:300]}


def walk_spaces(homeserver: str, token: str) -> Iterator[str]:
    """Every space on the homeserver that still has a local member."""
    start = 0
    for _ in range(MAX_PAGES):
        query = urllib.parse.urlencode({"from": start, "limit": PAGE_SIZE})
        status, page = _call(f"{homeserver}{ADMIN_ROOMS_PATH}?{query}", token)
        if status != 200:
            raise RuntimeError(f"Listing rooms failed: HTTP {status}: {page}")
        for room in page.get("rooms", []):
            if (
                room.get("room_type") == SPACE_ROOM_TYPE
                and room.get("joined_local_members", 1) > 0
            ):
                yield room["room_id"]
        if "next_batch" not in page:
            return
        start = page["next_batch"]
    raise RuntimeError(f"More than {MAX_PAGES} pages of rooms; refusing to continue")


def _state(events: List[Dict[str, Any]], event_type: str) -> Optional[Dict[str, Any]]:
    for event in events:
        content = event.get("content")
        if (
            event.get("type") == event_type
            and event.get("state_key", "") == ""
            and isinstance(content, dict)
        ):
            return content
    return None


def _state_event(
    events: List[Dict[str, Any]], event_type: str
) -> Optional[Dict[str, Any]]:
    for event in events:
        if event.get("type") == event_type and event.get("state_key", "") == "":
            return event
    return None


def _int(value: Any) -> Optional[int]:
    """A JSON integer as Dart's ``is int`` sees it on a phone: no bool, no
    float."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def sender_power(events: List[Dict[str, Any]], user_id: Any) -> int:
    """``user_id``'s power level as the app's Matrix SDK gives it
    (``Room.getPowerLevelByUserId``): a creator in room version 12 or later
    is above everyone; then the user's own level, the room's default, and 100
    for the room's creator or 0 for anyone else. A level that is not an
    integer is ignored, as the SDK's ``tryGet<int>`` ignores it."""
    create = _state_event(events, "m.room.create") or {}
    create_content = create.get("content")
    create_content = create_content if isinstance(create_content, dict) else {}
    version = create_content.get("room_version")
    creators = {create.get("sender")} | {
        c
        for c in (create_content.get("additional_creators") or [])
        if isinstance(c, str)
    }
    if (
        create
        and user_id in creators
        and isinstance(version, str)
        and version.isdigit()
        and int(version) >= 12
    ):
        return CREATOR_POWER
    levels = _state(events, "m.room.power_levels") or {}
    users = levels.get("users")
    own = _int(users.get(user_id)) if isinstance(users, dict) else None
    if own is not None:
        return own
    default = _int(levels.get("users_default"))
    if default is not None:
        return default
    return 100 if create and create.get("sender") == user_id else 0


def _due_at_ok(value: Any) -> bool:
    return (
        isinstance(value, str)
        and _HAS_UTC_OFFSET.search(value) is not None
        and _DART_DATE_TIME.match(value) is not None
    )


def _note_ok(value: Any) -> bool:
    # Dart counts a String's length in UTF-16 code units.
    return isinstance(value, str) and len(
        value.encode("utf-16-le", "surrogatepass")
    ) // 2 <= (MAX_NOTE_LENGTH)


def is_valid_list(content: Any) -> bool:
    """Whether the app's strict parse (``CourseMissionsEvent.tryParse``)
    accepts this record: any field of the wrong type, a version other than 1,
    a revision below 1, a duplicate Can-Do, an over-long note or an
    unreadable due date makes the whole record no list. ``missions: []`` is a
    list."""
    if not isinstance(content, dict):
        return False
    version = content.get("version")
    if isinstance(version, bool) or version != 1:
        return False
    revision = _int(content.get("revision"))
    if revision is None or revision < 1:
        return False
    time_zone = content.get("time_zone")
    if time_zone is not None and (not isinstance(time_zone, str) or not time_zone):
        return False
    missions = content.get("missions")
    if not isinstance(missions, list):
        return False
    seen = set()
    for mission in missions:
        if not isinstance(mission, dict):
            return False
        lo_id = mission.get("lo_id")
        if not isinstance(lo_id, str) or not lo_id or lo_id in seen:
            return False
        seen.add(lo_id)
        if not _strings(mission.get("activity_ids")):
            return False
        removed = mission.get("removed_activity_ids")
        if removed is not None and not _strings(removed):
            return False
        note = mission.get("note")
        if note is not None and not _note_ok(note):
            return False
        due_at = mission.get("due_at")
        if due_at is not None and not _due_at_ok(due_at):
            return False
    removed_missions = content.get("removed_missions")
    if removed_missions is not None:
        if not isinstance(removed_missions, list):
            return False
        for mission in removed_missions:
            if not isinstance(mission, dict):
                return False
            lo_id = mission.get("lo_id")
            ids = mission.get("activity_ids")
            shown = _int(mission.get("shown_count"))
            if (
                not isinstance(lo_id, str)
                or not lo_id
                or not isinstance(ids, list)
                or not _strings(ids)
                or shown is None
                or not 0 <= shown <= len(ids)
            ):
                return False
    return True


def list_record(
    events: List[Dict[str, Any]],
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """How the app reads the space's ``pangea.course_missions`` record (the
    ``courseMissions`` getter), and the record's event. Only VALID is a list
    of the course's own; every other kind shows the quest live."""
    event = _state_event(events, COURSE_MISSIONS_TYPE)
    if event is None:
        return NO_RECORD, None
    content = event.get("content")
    if content == {}:
        return EMPTY, event
    if sender_power(events, event.get("sender")) < COURSE_ADMIN_POWER:
        return NOT_ADMIN, event
    if not is_valid_list(content):
        return MALFORMED, event
    return VALID, event


def _plan_request(
    events: List[Dict[str, Any]], room_id: str
) -> Optional[Dict[str, Any]]:
    """The set_course_plan body that keeps this space on its quest, name and
    topic, or None when it is not a course."""
    plan = _state(events, COURSE_PLAN_TYPES[0]) or {}
    quest = next(
        (plan[k] for k in PLAN_ID_KEYS if isinstance(plan.get(k), str) and plan[k]),
        None,
    )
    if quest is None:
        return None
    name = (_state(events, "m.room.name") or {}).get("name")
    topic = (_state(events, "m.room.topic") or {}).get("topic")
    return {
        "room_id": room_id,
        "quest_id": quest,
        "expected_quest_id": quest,
        "title": name if isinstance(name, str) else "",
        "description": topic if isinstance(topic, str) else "",
    }


def parse_rooms(text: str) -> List[Tuple[str, str]]:
    """``(room id, list event id)`` per line of a --rooms file."""
    rooms: List[Tuple[str, str]] = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if (
            len(parts) != 2
            or not parts[0].startswith("!")
            or not parts[1].startswith("$")
        ):
            raise SystemExit(
                f"--rooms line {number}: expected '<room id> <list event id>'"
            )
        rooms.append((parts[0], parts[1]))
    return rooms


def parse_undo(text: str) -> List[Tuple[str, str, str]]:
    """``(room id, current list event id, earlier list event id)`` per line of
    an --undo file, as a --keep-progress commit writes them."""
    rooms: List[Tuple[str, str, str]] = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if (
            len(parts) != 3
            or not parts[0].startswith("!")
            or not all(p.startswith("$") for p in parts[1:])
        ):
            raise SystemExit(
                f"--undo line {number}: expected "
                "'<room id> <current list event id> <earlier list event id>'"
            )
        rooms.append((parts[0], parts[1], parts[2]))
    return rooms


def _count(value: Any) -> str:
    return str(value) if isinstance(value, int) else "unknown"


def _print_merge(room_id: str, quest_id: str, built: Dict[str, Any]) -> None:
    """Per room and Can-Do, what following the quest changes; "nothing lost"
    only when the server found nothing lost."""
    lost = built.get("lost") or []
    verdict = "nothing lost" if built.get("nothing_lost") and not lost else "LOSES:"
    print(f"  {room_id}: quest {quest_id}: {built.get('missions')} Can-Dos, {verdict}")
    for item in lost:
        print(f"      lost {item}")
    totals = built.get("totals") or {}
    print(
        "    as the app shows it: "
        f"{_count(totals.get('shown_before'))} activities shown -> "
        f"{_count(totals.get('shown_after'))}, "
        f"{_count(totals.get('moved_to_removed'))} moved to removed, "
        f"Can-Dos showing nothing {_count(totals.get('empty_before'))} -> "
        f"{_count(totals.get('empty_after'))}"
    )
    for entry in built.get("entries") or []:
        status = entry.get("status")
        if status == "removed_by_course":
            print(
                f"    {entry['lo_id']}: removed_by_course, left out as the course has it"
            )
            continue
        if status == "course_only":
            print(
                f"    {entry['lo_id']}: course_only, the quest no longer has this "
                "Can-Do; kept as it is (learners may have progress on it)"
            )
            continue
        if status == "quest_empty":
            print(
                f"    {entry['lo_id']}: EMPTY, the quest lists nothing for this "
                "Can-Do; kept as it is, not written empty"
            )
            continue
        line = (
            f"    {entry['lo_id']}: {status}, "
            f"list names {entry['shown_before']} -> shows {entry['shown_after']}, "
            f"{entry['moved_to_removed']} moved to removed, "
            f"{entry['back_to_shown']} shown again, "
            f"{entry['removed_after']} removed in all"
        )
        if entry.get("note"):
            line += f", note {entry['note']}"
        print(line)


def _room_events(
    homeserver: str, token: str, room_id: str
) -> Optional[List[Dict[str, Any]]]:
    path = f"{ADMIN_ROOMS_PATH}/{urllib.parse.quote(room_id, safe='')}/state"
    status, page = _call(f"{homeserver}{path}", token)
    if status != 200:
        print(f"  {room_id}: state unreadable (HTTP {status})")
        return None
    return page.get("state") or []


def run_replace(
    homeserver: str,
    token: str,
    rooms: List[Tuple[str, str]],
    commit: bool,
    keep_progress: bool = False,
    allow_teacher_list: AbstractSet[str] = frozenset(),
    undo_out: Optional[IO[str]] = None,
) -> int:
    """Replace each named list; per room, what changes. With
    ``keep_progress`` the list follows its quest and keeps every id it credits
    (set_course_plan ``keep_progress``), and each room written leaves an undo
    line: ``<room id> <new list event id> <replaced list event id>``."""
    replaced, problems = 0, 0
    for room_id, event_id in rooms:
        events = _room_events(homeserver, token, room_id)
        body = _plan_request(events, room_id) if events is not None else None
        if body is None:
            if events is not None:
                print(f"  {room_id}: not a course")
            problems += 1
            continue
        if not body["title"]:
            print(f"  {room_id}: no name; set_course_plan needs one")
            problems += 1
            continue
        request = {**body, "replace_copy_event_id": event_id}
        if keep_progress:
            request["keep_progress"] = True
        if room_id in allow_teacher_list:
            request["allow_teacher_list"] = True
        status, answer = _call(
            f"{homeserver}{SET_COURSE_PLAN_PATH}",
            token,
            {**request, "dry_run": not commit},
        )
        answer = answer if isinstance(answer, dict) else {}
        built = answer.get("can_do_list") or {}
        if status == 409 and answer.get("code") == "teacher_list":
            print(
                f"  {room_id}: refused, a teacher published this list "
                "(name the room with --allow-teacher-list to follow the quest anyway)"
            )
            problems += 1
        elif status == 409 and answer.get("code") == "would_lose":
            print(f"  {room_id}: refused, following the quest would lose:")
            for item in answer.get("lost") or []:
                print(f"      {item}")
            problems += 1
        elif status == 409 and "current_copy_event_id" in answer:
            print(
                f"  {room_id}: left alone, its list was published over "
                f"(now {answer['current_copy_event_id']})"
            )
            problems += 1
        elif status != 200 or not built.get("built"):
            print(
                f"  {room_id}: quest {body['quest_id']} HTTP {status} "
                f"{answer.get('error') or ''} {built}"
            )
            problems += 1
        else:
            print(
                f"  {room_id}: quest {body['quest_id']}: "
                f"{built.get('current_activities')} activities now, "
                f"{built.get('rebuilt_activities')} rebuilt, "
                f"{built.get('current_outside_selection')} outside the selection"
            )
            if keep_progress:
                _print_merge(room_id, body["quest_id"], built)
            replaced += 1
            if commit and keep_progress:
                # The id the server reports for the list it wrote, never the
                # room's latest list: a teacher may have published since.
                new_id = answer.get("can_do_list_event_id")
                if not isinstance(new_id, str):
                    print(
                        f"    undo: {room_id}: the server named no list event; "
                        "find it in the room"
                    )
                    problems += 1
                else:
                    line = f"{room_id} {new_id} {event_id}"
                    print(f"    undo: {line}")
                    if undo_out is not None:
                        undo_out.write(line + "\n")
                        undo_out.flush()
        time.sleep(PAUSE_SECONDS)
    print(
        f"\n{replaced} {'replaced' if commit else 'would be replaced'}, "
        f"{problems} need a look"
    )
    return 1 if problems else 0


def run_undo(
    homeserver: str, token: str, rooms: List[Tuple[str, str, str]], commit: bool
) -> int:
    """Write each room's earlier list back over the named current one."""
    restored, problems = 0, 0
    for room_id, current_id, earlier_id in rooms:
        events = _room_events(homeserver, token, room_id)
        body = _plan_request(events, room_id) if events is not None else None
        if body is None:
            if events is not None:
                print(f"  {room_id}: not a course")
            problems += 1
            continue
        if not body["title"]:
            print(f"  {room_id}: no name; set_course_plan needs one")
            problems += 1
            continue
        status, answer = _call(
            f"{homeserver}{SET_COURSE_PLAN_PATH}",
            token,
            {
                **body,
                "replace_copy_event_id": current_id,
                "restore_copy_event_id": earlier_id,
                "dry_run": not commit,
            },
        )
        answer = answer if isinstance(answer, dict) else {}
        report = answer.get("can_do_list") or {}
        if status == 409 and "current_copy_event_id" in answer:
            print(
                f"  {room_id}: left alone, its list was published over "
                f"(now {answer['current_copy_event_id']})"
            )
            problems += 1
        elif status != 200:
            print(f"  {room_id}: HTTP {status} {answer.get('error') or ''}")
            problems += 1
        else:
            print(
                f"  {room_id}: {earlier_id} restored over {current_id}, "
                f"revision {report.get('previous_revision')} -> {report.get('revision')}"
            )
            restored += 1
        time.sleep(PAUSE_SECONDS)
    print(
        f"\n{restored} {'restored' if commit else 'would be restored'}, "
        f"{problems} need a look"
    )
    return 1 if problems else 0


def needed_request(
    events: List[Dict[str, Any]], room_id: str
) -> Optional[Dict[str, Any]]:
    """The set_course_plan body that builds this space's list, or None when it
    is not a course or already holds a list the app reads as its own. An
    unread record is named in ``replace_copy_event_id``, so the space is
    written only while it still holds that very record."""
    kind, event = list_record(events)
    if kind == VALID:
        return None
    body = _plan_request(events, room_id)
    if body is None or event is None:
        return body
    event_id = event.get("event_id")
    # A record with no event id cannot be named; the server would refuse a
    # plain request for a record with content, so the space is reported.
    return {**body, "replace_copy_event_id": event_id}


def _read_back(
    homeserver: str, token: str, room_id: str, new_id: Optional[str]
) -> bool:
    """After a commit: the space now holds a list the app reads as its own,
    with at least one Can-Do, and it is the list just written."""
    events = _room_events(homeserver, token, room_id)
    if events is None:
        return False
    kind, event = list_record(events)
    content = (event or {}).get("content") or {}
    if kind != VALID or not content.get("missions"):
        print(f"    READ-BACK FAILED: {room_id}: the app reads its record as {kind}")
        return False
    if new_id is not None and event is not None and event.get("event_id") != new_id:
        print(
            f"    READ-BACK: {room_id}: its list is now {event.get('event_id')}, "
            f"not the {new_id} written (published over since)"
        )
        return False
    return True


def run(
    homeserver: str,
    token: str,
    commit: bool,
    undo_out: Optional[IO[str]] = None,
) -> int:
    written, problems, skipped = 0, 0, 0
    found: Dict[str, List[str]] = {kind: [] for kind in (NO_RECORD, *UNREAD_KINDS)}
    for room_id in walk_spaces(homeserver, token):
        path = f"{ADMIN_ROOMS_PATH}/{urllib.parse.quote(room_id, safe='')}/state"
        status, page = _call(f"{homeserver}{path}", token)
        if status != 200:
            print(f"  {room_id}: state unreadable (HTTP {status})")
            problems += 1
            continue
        events = page.get("state") or []
        body = needed_request(events, room_id)
        if body is None:
            skipped += 1
            continue
        kind, _ = list_record(events)
        found[kind].append(room_id)
        replaced = body.get("replace_copy_event_id")
        label = kind if kind == NO_RECORD else f"record {kind} {replaced}"
        if kind != NO_RECORD and not isinstance(replaced, str):
            print(f"  {room_id}: {label}: the record has no event id to name")
            problems += 1
            continue
        if not body["title"]:
            print(f"  {room_id}: {label}: no name; set_course_plan needs one")
            problems += 1
            continue
        status, answer = _call(
            f"{homeserver}{SET_COURSE_PLAN_PATH}",
            token,
            {**body, "dry_run": not commit},
        )
        answer = answer if isinstance(answer, dict) else {}
        built = answer.get("can_do_list") or {}
        if status == 409 and answer.get("code") == "teacher_list":
            print(
                f"  {room_id}: {label}: refused, the record has fields only "
                "Content Studio writes; left for a person to decide"
            )
            problems += 1
        elif status == 409 and "current_copy_event_id" in answer:
            print(
                f"  {room_id}: {label}: left alone, a list was published over it "
                f"(now {answer['current_copy_event_id']})"
            )
            problems += 1
        elif status != 200 or not built.get("built"):
            print(
                f"  {room_id}: {label}: quest {body['quest_id']} HTTP {status} "
                f"{answer.get('error') or ''} {built}"
            )
            problems += 1
        else:
            print(
                f"  {room_id}: {label}: quest {body['quest_id']} -> "
                f"{built.get('missions')} Can-Dos"
            )
            written += 1
            if commit:
                new_id = answer.get("can_do_list_event_id")
                new_id = new_id if isinstance(new_id, str) else None
                if not _read_back(homeserver, token, room_id, new_id):
                    problems += 1
                if isinstance(replaced, str):
                    if new_id is None:
                        print(
                            f"    undo: {room_id}: the server named no list "
                            "event; find it in the room"
                        )
                        problems += 1
                    else:
                        # Commented out: a restore would not bring back
                        # what the app showed (module docstring).
                        line = (
                            f"# record was {kind}, not for --undo: "
                            f"{room_id} {new_id} {replaced}"
                        )
                        print(f"    undo: {line}")
                        if undo_out is not None:
                            undo_out.write(line + "\n")
                            undo_out.flush()
        time.sleep(PAUSE_SECONDS)
    print(f"\nSpaces with no list record: {len(found[NO_RECORD])}")
    for room_id in found[NO_RECORD]:
        print(f"  {room_id}")
    unread = sum(len(found[kind]) for kind in UNREAD_KINDS)
    print(f"Spaces whose list record the app does not read as a list: {unread}")
    for kind in UNREAD_KINDS:
        print(f"  {kind}: {len(found[kind])}")
        for room_id in found[kind]:
            print(f"    {room_id}")
    print(
        f"\n{written} {'written' if commit else 'would be written'}, "
        f"{skipped} left alone (have a list or are not courses), {problems} need a look"
    )
    return 1 if problems else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--homeserver", required=True)
    parser.add_argument(
        "--commit", action="store_true", help="write (default: dry run)"
    )
    parser.add_argument("--confirm-production", action="store_true")
    parser.add_argument(
        "--rooms",
        help="replace the lists named in this file (<room id> <list event id> "
        "per line) instead of building missing ones",
    )
    parser.add_argument(
        "--keep-progress",
        action="store_true",
        help="with --rooms: follow the quest, moving every id no longer chosen "
        "to removed_activity_ids and keeping due dates, notes and the course's "
        "own Can-Dos",
    )
    parser.add_argument(
        "--allow-teacher-list",
        action="append",
        default=[],
        metavar="ROOM_ID",
        help="with --rooms: replace this room's list even though a teacher "
        "published it (repeat per room)",
    )
    parser.add_argument(
        "--undo-out",
        help="with --commit, and --rooms --keep-progress or no --rooms: append "
        "each written room's undo line to this file",
    )
    parser.add_argument(
        "--undo",
        help="write each room's earlier list back (<room id> <current list "
        "event id> <earlier list event id> per line, as --undo-out writes them)",
    )
    args = parser.parse_args(argv)
    if (args.keep_progress or args.allow_teacher_list) and not args.rooms:
        raise SystemExit("--keep-progress and --allow-teacher-list need --rooms")
    if args.undo_out and args.undo:
        raise SystemExit("--undo-out is for a run that writes lists, not --undo")
    if args.undo and args.rooms:
        raise SystemExit("--undo and --rooms are separate runs")
    token = os.environ.get("MATRIX_ADMIN_TOKEN")
    if not token:
        raise SystemExit("MATRIX_ADMIN_TOKEN must be set")
    homeserver = args.homeserver.rstrip("/")
    if (
        urllib.parse.urlparse(homeserver).hostname == PRODUCTION_HOST
        and not args.confirm_production
    ):
        raise SystemExit(
            f"REFUSING: {homeserver} is production; pass --confirm-production"
        )
    print("COMMIT" if args.commit else "DRY RUN")
    if args.rooms:
        with open(args.rooms, encoding="utf-8") as f:
            rooms = parse_rooms(f.read())
        if not args.undo_out:
            return run_replace(
                homeserver,
                token,
                rooms,
                args.commit,
                keep_progress=args.keep_progress,
                allow_teacher_list=frozenset(args.allow_teacher_list),
            )
        with open(args.undo_out, "a", encoding="utf-8") as undo_out:
            return run_replace(
                homeserver,
                token,
                rooms,
                args.commit,
                keep_progress=args.keep_progress,
                allow_teacher_list=frozenset(args.allow_teacher_list),
                undo_out=undo_out,
            )
    if args.undo:
        with open(args.undo, encoding="utf-8") as f:
            return run_undo(homeserver, token, parse_undo(f.read()), args.commit)
    if not args.undo_out:
        return run(homeserver, token, args.commit)
    with open(args.undo_out, "a", encoding="utf-8") as undo_out:
        return run(homeserver, token, args.commit, undo_out=undo_out)


if __name__ == "__main__":  # pragma: no cover - entry point
    sys.exit(main())
