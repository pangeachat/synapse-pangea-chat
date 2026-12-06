"""A course's own Can-Do list and its activity pins, as the room preview shows
them to someone who has not joined the course (pangeachat/client#9848).

The room preview answers any signed-in user for any room id, so neither event
is returned as stored:

- ``pangea.course_missions`` keeps its version and revision and each Can-Do's
  id, activity ids and note: what a preview of the course shows. Due dates,
  the time zone, hidden and removed activities, and the fields only Content
  Studio reads stay out.
- ``pangea.teacher_mode`` keeps only ``pinned_activities_by_objective``, which a
  course without its own list shows instead.

A preview shows the list the course's members see. The app refuses a whole
list when one field fails its strict parse (``CourseMissionsEvent.tryParse``),
a field the preview leaves out included, so the list is first checked as that
parse checks it, and a list the app would refuse is previewed as no list.
Whether its sender is a course admin is checked where the room's state is read
(``get_room_preview``).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Set, TypeGuard

# The app's own values (CourseMissionsEvent.schemaVersion, .maxNoteLength); the
# note is measured in UTF-16 units, as Dart measures a string.
COURSE_MISSIONS_VERSION = 1
MAX_NOTE_LENGTH = 280
PINS_KEY = "pinned_activities_by_objective"

# The app's test of a due date (CourseMissionsEvent._hasUtcOffset): it ends in
# Z or an offset. Dart's "." stops at every line terminator, its "$" only at
# the end of the text, and its "\d" is an ASCII digit.
_HAS_UTC_OFFSET = re.compile(r"T[^\n\r  ]*(Z|[+-][0-9]{2}:?[0-9]{2})\Z")
# The grammar of Dart's DateTime.parse, which the app runs on it next.
_DART_DATE_TIME = re.compile(
    r"([+-]?[0-9]{4,6})-?([0-9]{2})-?([0-9]{2})"
    r"(?:[ T]([0-9]{2})(?::?([0-9]{2})(?::?([0-9]{2})(?:[.,]([0-9]+))?)?)?"
    r"( ?[zZ]| ?([-+])([0-9]{2})(?::?([0-9]{2}))?)?)?"
)
# Dart's DateTime range: 100,000,000 days either side of 1970.
_DART_MAX_MICROSECONDS = 100_000_000 * 86_400 * 1_000_000


def course_missions_preview(content: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The Can-Do list as the preview returns it, or None when the app would
    refuse ``content``."""
    version = content.get("version")
    revision = content.get("revision")
    time_zone = content.get("time_zone")
    missions = content.get("missions")
    if (
        isinstance(version, bool)
        or version != COURSE_MISSIONS_VERSION
        or not _whole_number(revision)
        or revision < 1
        or (time_zone is not None and (not isinstance(time_zone, str) or not time_zone))
        or not isinstance(missions, list)
    ):
        return None
    shown: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for mission in missions:
        entry = _shown_can_do(mission, seen)
        if entry is None:
            return None
        shown.append(entry)
    removed = content.get("removed_missions")
    if removed is not None and not (
        isinstance(removed, list) and all(_removed_can_do_reads(m) for m in removed)
    ):
        return None
    return {"version": version, "revision": revision, "missions": shown}


def teacher_mode_preview(content: Mapping[str, Any]) -> Dict[str, Any]:
    """Only the activity pins of the teacher settings, as the app reads them
    (``TeacherModeModel.fromJson``): Can-Do id to activity ids, where an entry
    that is not a list is skipped and a list keeps only its strings. Empty when
    the settings carry no pins."""
    pins = content.get(PINS_KEY)
    if not isinstance(pins, dict):
        return {}
    return {
        PINS_KEY: {
            lo_id: [activity_id for activity_id in ids if isinstance(activity_id, str)]
            for lo_id, ids in pins.items()
            if isinstance(ids, list)
        }
    }


def _shown_can_do(mission: Any, seen: Set[str]) -> Optional[Dict[str, Any]]:
    """One Can-Do as the preview returns it: its id, activity ids and note.
    None when the app would refuse it, for its due date or hidden activities
    too. Adds its id to ``seen``: the app refuses a Can-Do listed twice."""
    if not isinstance(mission, dict):
        return None
    lo_id = mission.get("lo_id")
    activity_ids = mission.get("activity_ids")
    hidden = mission.get("removed_activity_ids")
    note = mission.get("note")
    due_at = mission.get("due_at")
    if (
        not isinstance(lo_id, str)
        or not lo_id
        or lo_id in seen
        or not _string_list(activity_ids)
        or (hidden is not None and not _string_list(hidden))
        or (
            note is not None
            and (not isinstance(note, str) or _utf16_length(note) > MAX_NOTE_LENGTH)
        )
        or (due_at is not None and not _is_due_instant(due_at))
    ):
        return None
    seen.add(lo_id)
    entry: Dict[str, Any] = {"lo_id": lo_id, "activity_ids": activity_ids}
    if note is not None:
        entry["note"] = note
    return entry


def _removed_can_do_reads(mission: Any) -> bool:
    """Whether the app reads one of the list's removed Can-Dos."""
    if not isinstance(mission, dict):
        return False
    lo_id = mission.get("lo_id")
    activity_ids = mission.get("activity_ids")
    shown_count = mission.get("shown_count")
    return (
        isinstance(lo_id, str)
        and bool(lo_id)
        and _string_list(activity_ids)
        and _whole_number(shown_count)
        and 0 <= shown_count <= len(activity_ids)
    )


def _is_due_instant(value: Any) -> bool:
    """Whether the app reads ``value`` as a Can-Do's due date."""
    return (
        isinstance(value, str)
        and _HAS_UTC_OFFSET.search(value) is not None
        and _dart_parses(value)
    )


def _dart_parses(text: str) -> bool:
    """Whether Dart's ``DateTime.tryParse`` reads ``text``: its grammar, then
    its range. Dart carries a field past its limit into the next one (month 13
    is January of the next year), so only the range refuses a date the grammar
    takes. A phone's 64-bit arithmetic wraps for a year past about 292,000 and
    can read one; this refuses it, as the app on the web does."""
    match = _DART_DATE_TIME.fullmatch(text)
    if match is None:
        return False
    year, month, day = int(match[1]), int(match[2]), int(match[3])
    hour, minute, second = (int(match[i] or 0) for i in (4, 5, 6))
    if match[9] is not None:
        sign = -1 if match[9] == "-" else 1
        minute -= sign * (int(match[10]) * 60 + int(match[11] or 0))
    year += (month - 1) // 12
    month = (month - 1) % 12 + 1
    days = _days_from_civil(year, month, 1) + day - 1
    seconds = ((days * 24 + hour) * 60 + minute) * 60 + second
    # Dart keeps the first six digits of a fraction of a second.
    microseconds = int(((match[7] or "") + "000000")[:6])
    return abs(seconds * 1_000_000 + microseconds) <= _DART_MAX_MICROSECONDS


def _days_from_civil(year: int, month: int, day: int) -> int:
    """Days from 1970-01-01 to a date of the proleptic Gregorian calendar, for
    any year (Howard Hinnant's days_from_civil)."""
    if month <= 2:
        year -= 1
    era = year // 400
    year_of_era = year - era * 400
    day_of_year = (153 * (month - 3 if month > 2 else month + 9) + 2) // 5 + day - 1
    day_of_era = year_of_era * 365 + year_of_era // 4 - year_of_era // 100 + day_of_year
    return era * 146097 + day_of_era - 719468


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _string_list(value: Any) -> TypeGuard[List[str]]:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _whole_number(value: Any) -> TypeGuard[int]:
    """A JSON integer as Dart's ``is int`` reads one: never a bool."""
    return isinstance(value, int) and not isinstance(value, bool)
