"""Unit tests for the operator script that gives course spaces with no Can-Do
list of their own one (scripts/write_course_copies.py, admin-dash-api#472)."""

from __future__ import annotations

import importlib.util
import io
import os
import unittest
from contextlib import redirect_stdout
from typing import Any, Dict, List, Optional
from unittest import mock

_SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts",
    "write_course_copies.py",
)
_spec = importlib.util.spec_from_file_location("write_course_copies", _SCRIPT)
assert _spec is not None and _spec.loader is not None
script: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)

HS = "https://matrix.staging.pangea.chat"


def _space(
    quest: Optional[str] = "q1",
    name: str = "My class",
    topic: str = "Mine",
    has_list: bool = False,
) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = [
        {"type": "m.room.name", "state_key": "", "content": {"name": name}},
        {"type": "m.room.topic", "state_key": "", "content": {"topic": topic}},
    ]
    if quest is not None:
        events.append(
            {"type": "pangea.course_plan", "state_key": "", "content": {"uuid": quest}}
        )
    if has_list:
        events.append(
            {"type": "pangea.course_missions", "state_key": "", "content": {}}
        )
    return events


ADMIN = "@teacher:x"
STUDENT = "@student:x"
VALID_LIST: Dict[str, Any] = {
    "version": 1,
    "revision": 2,
    "missions": [{"lo_id": "lo1", "activity_ids": ["a1", "a2"]}],
}


def _course(
    list_content: Any = None,
    sender: str = ADMIN,
    event_id: Optional[str] = "$list",
    quest: Optional[str] = "q1",
    name: str = "My class",
    users: Optional[Dict[str, Any]] = None,
    users_default: Any = 0,
    room_version: str = "10",
    creator: str = "@creator:x",
) -> List[Dict[str, Any]]:
    """A course space's state as the admin API returns it, with its Can-Do
    list record when ``list_content`` is given."""
    levels: Dict[str, Any] = {"users": {ADMIN: 100} if users is None else users}
    if users_default is not None:
        levels["users_default"] = users_default
    events = _space(quest, name=name) + [
        {
            "type": "m.room.create",
            "state_key": "",
            "sender": creator,
            "content": {"room_version": room_version},
        },
        {"type": "m.room.power_levels", "state_key": "", "content": levels},
    ]
    if list_content is not None:
        record: Dict[str, Any] = {
            "type": "pangea.course_missions",
            "state_key": "",
            "sender": sender,
            "content": list_content,
        }
        if event_id is not None:
            record["event_id"] = event_id
        events.append(record)
    return events


class TestHowTheAppReadsTheRecord(unittest.TestCase):
    """list_record and is_valid_list follow client v5.1.0+1
    course_missions_event.dart: courseMissions and CourseMissionsEvent.tryParse."""

    def kind(self, events: List[Dict[str, Any]]) -> str:
        return script.list_record(events)[0]

    def test_no_record_empty_record_and_a_valid_list(self) -> None:
        self.assertEqual(self.kind(_course()), script.NO_RECORD)
        self.assertEqual(self.kind(_course({})), script.EMPTY)
        # Empty is reported as empty whoever sent it.
        self.assertEqual(self.kind(_course({}, sender=STUDENT)), script.EMPTY)
        self.assertEqual(self.kind(_course(VALID_LIST)), script.VALID)

    def test_a_list_with_no_can_dos_is_still_a_list(self) -> None:
        self.assertEqual(
            self.kind(_course({"version": 1, "revision": 1, "missions": []})),
            script.VALID,
        )

    def test_a_list_from_below_power_level_100_is_no_list(self) -> None:
        self.assertEqual(
            self.kind(_course(VALID_LIST, sender=STUDENT)), script.NOT_ADMIN
        )
        self.assertEqual(
            self.kind(_course(VALID_LIST, users={ADMIN: 99})), script.NOT_ADMIN
        )
        # users_default counts, as the SDK reads it.
        self.assertEqual(
            self.kind(_course(VALID_LIST, sender=STUDENT, users={}, users_default=100)),
            script.VALID,
        )
        # A level that is not an integer is ignored (tryGet<int>).
        self.assertEqual(
            self.kind(_course(VALID_LIST, users={ADMIN: "100"})), script.NOT_ADMIN
        )

    def test_the_creator(self) -> None:
        # Room version 12 and later: a creator outranks everyone.
        self.assertEqual(
            self.kind(
                _course(VALID_LIST, sender="@creator:x", room_version="12", users={})
            ),
            script.VALID,
        )
        # Before 12, the creator's level is read like anyone's...
        self.assertEqual(
            self.kind(_course(VALID_LIST, sender="@creator:x", users={})),
            script.NOT_ADMIN,
        )
        # ...and is 100 only when the room sets no level that applies.
        self.assertEqual(
            self.kind(
                _course(VALID_LIST, sender="@creator:x", users={}, users_default=None)
            ),
            script.VALID,
        )

    def test_any_malformed_field_makes_the_whole_record_no_list(self) -> None:
        def mission(**fields: Any) -> Dict[str, Any]:
            return {**VALID_LIST, "missions": [{**VALID_LIST["missions"][0], **fields}]}

        def removed(**fields: Any) -> Dict[str, Any]:
            entry = {"lo_id": "lo9", "activity_ids": ["a9"], "shown_count": 1}
            return {**VALID_LIST, "removed_missions": [{**entry, **fields}]}

        bad = {
            "not an object": ["x"],
            "version 2": {**VALID_LIST, "version": 2},
            "version true": {**VALID_LIST, "version": True},
            "no revision": {k: v for k, v in VALID_LIST.items() if k != "revision"},
            "revision 0": {**VALID_LIST, "revision": 0},
            "revision 2.0": {**VALID_LIST, "revision": 2.0},
            "revision true": {**VALID_LIST, "revision": True},
            "empty time zone": {**VALID_LIST, "time_zone": ""},
            "missions not a list": {**VALID_LIST, "missions": {}},
            "mission not an object": {**VALID_LIST, "missions": ["lo1"]},
            "empty lo_id": mission(lo_id=""),
            "duplicate Can-Do": {
                **VALID_LIST,
                "missions": [VALID_LIST["missions"][0]] * 2,
            },
            "activity id not a string": mission(activity_ids=["a1", 2]),
            "no activity_ids": {
                **VALID_LIST,
                "missions": [{"lo_id": "lo1"}],
            },
            "removed ids not a list": mission(removed_activity_ids="a1"),
            "note over 280": mission(note="x" * 281),
            # Dart counts UTF-16 code units: each of these emoji is two.
            "note over 280 in UTF-16": mission(note="\U0001f600" * 141),
            "lone surrogates over 280": mission(note="\ud800" * 281),
            "due date with no offset": mission(due_at="2026-01-01T00:00:00"),
            "due date only a date": mission(due_at="2026-01-01Z"),
            "due date with a trailing newline": mission(
                due_at="2026-01-01T00:00:00Z\n"
            ),
            "due date not a string": mission(due_at=1767225600),
            "removed_missions not a list": {**VALID_LIST, "removed_missions": {}},
            "removed shown_count above its ids": removed(shown_count=2),
            "removed shown_count true": removed(shown_count=True),
            "removed with no lo_id": removed(lo_id=""),
        }
        for reason, content in bad.items():
            with self.subTest(reason):
                self.assertFalse(script.is_valid_list(content))
                self.assertEqual(self.kind(_course(content)), script.MALFORMED)

    def test_what_tryparse_accepts(self) -> None:
        good = {
            "note at 280": {
                **VALID_LIST,
                "missions": [{"lo_id": "lo1", "activity_ids": [], "note": "x" * 280}],
            },
            "note of 140 two-unit emoji": {
                **VALID_LIST,
                "missions": [
                    {"lo_id": "lo1", "activity_ids": [], "note": "\U0001f600" * 140}
                ],
            },
            "every optional field": {
                "version": 1,
                "revision": 7,
                "time_zone": "America/New_York",
                "missions": [
                    {
                        "lo_id": "lo1",
                        "activity_ids": ["a1"],
                        "removed_activity_ids": ["a0"],
                        "note": None,
                        "due_at": "2026-01-01T23:59:00-05:00",
                    },
                    {"lo_id": "lo2", "activity_ids": [], "due_at": "20260101T0000Z"},
                ],
                "removed_missions": [
                    {"lo_id": "lo3", "activity_ids": ["a3"], "shown_count": 0}
                ],
                "unknown_field": True,
            },
            "version 1.0": {**VALID_LIST, "version": 1.0},
        }
        for reason, content in good.items():
            with self.subTest(reason):
                self.assertTrue(script.is_valid_list(content))


class TestWriteCourseCopies(unittest.TestCase):
    def _run(
        self,
        rooms: Dict[str, Any],
        commit: bool = False,
        answer: tuple = (
            200,
            {
                "can_do_list": {"built": True, "missions": 3},
                "can_do_list_event_id": "$new",
            },
        ),
        undo_out: Optional[io.StringIO] = None,
    ) -> tuple:
        """``rooms`` maps a room to its state, or to a list of states read in
        turn (the last repeats): the walk's read, then a commit's read-back."""
        posts: List[Dict[str, Any]] = []
        reads: Dict[str, int] = {}

        def call(url: str, token: str, body: Optional[Dict[str, Any]] = None) -> tuple:
            if body is not None:
                posts.append(body)
                return answer
            room = next(
                r for r in rooms if r.replace("!", "%21").replace(":", "%3A") in url
            )
            states = rooms[room]
            if isinstance(states, tuple):
                n = reads.get(room, 0)
                reads[room] = n + 1
                state = states[min(n, len(states) - 1)]
            else:
                state = states
            return (200, {"state": state}) if state is not None else (500, {})

        out = io.StringIO()
        with (
            mock.patch.object(script, "_call", side_effect=call),
            mock.patch.object(script, "walk_spaces", return_value=iter(rooms)),
            mock.patch.object(script.time, "sleep"),
            redirect_stdout(out),
        ):
            code = script.run(HS, "t", commit, undo_out=undo_out)
        return code, posts, out.getvalue()

    def test_a_course_with_no_list_is_sent_its_own_quest_name_and_topic(
        self,
    ) -> None:
        code, posts, _ = self._run(
            {
                "!a:x": _space("q1"),
                "!b:x": _course(VALID_LIST),
                "!c:x": _space(None),
                "!d:x": _course({"version": 1, "revision": 1, "missions": []}),
                "!e:x": _course({}, quest=None),
            },
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            posts,
            [
                {
                    "room_id": "!a:x",
                    "quest_id": "q1",
                    "expected_quest_id": "q1",
                    "title": "My class",
                    "description": "Mine",
                    "dry_run": True,
                }
            ],
        )

    def test_a_record_the_app_reads_as_no_list_is_replaced_by_its_event_id(
        self,
    ) -> None:
        code, posts, out = self._run(
            {
                "!empty:x": _course({}, event_id="$e"),
                "!bad:x": _course({"version": 2}, event_id="$m"),
                "!student:x": _course(VALID_LIST, sender=STUDENT, event_id="$s"),
                "!none:x": _course(),
                "!ok:x": _course(VALID_LIST),
            },
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            [(p["room_id"], p.get("replace_copy_event_id")) for p in posts],
            [
                ("!empty:x", "$e"),
                ("!bad:x", "$m"),
                ("!student:x", "$s"),
                ("!none:x", None),
            ],
        )
        self.assertTrue(all(p["dry_run"] for p in posts))
        # The report keeps spaces with no record apart from unread ones.
        self.assertIn("Spaces with no list record: 1\n  !none:x\n", out)
        self.assertIn(
            "Spaces whose list record the app does not read as a list: 3\n"
            "  empty ({}): 1\n    !empty:x\n"
            "  malformed: 1\n    !bad:x\n"
            "  sent below power level 100: 1\n    !student:x\n",
            out,
        )
        self.assertIn("!empty:x: record empty ({}) $e: quest q1 -> 3 Can-Dos", out)
        self.assertIn("4 would be written, 1 left alone", out)

    def test_commit_reads_back_and_leaves_undo_lines(self) -> None:
        written = _course(VALID_LIST, event_id="$new")
        undo = io.StringIO()
        code, posts, out = self._run(
            {
                "!empty:x": (_course({}, event_id="$e"), written),
                "!bad:x": (_course({"version": 2}, event_id="$m"), written),
                "!student:x": (
                    _course(VALID_LIST, sender=STUDENT, event_id="$s"),
                    written,
                ),
                "!none:x": (_course(), written),
            },
            commit=True,
            undo_out=undo,
        )
        self.assertEqual(code, 0, out)
        self.assertFalse(any(p["dry_run"] for p in posts))
        # Every replaced record's line is a comment, which
        # --undo skips. A space with no record has no undo line at all.
        self.assertEqual(
            undo.getvalue(),
            "# record was empty ({}), not for --undo: !empty:x $new $e\n"
            "# record was malformed, not for --undo: !bad:x $new $m\n"
            "# record was sent below power level 100, not for --undo: "
            "!student:x $new $s\n",
        )
        self.assertEqual(script.parse_undo(undo.getvalue()), [])
        self.assertIn("4 written", out)

    def test_a_read_back_that_is_still_no_list_exits_1(self) -> None:
        code, _, out = self._run(
            {"!empty:x": (_course({}, event_id="$e"), _course({}, event_id="$e"))},
            commit=True,
        )
        self.assertEqual(code, 1)
        self.assertIn(
            "READ-BACK FAILED: !empty:x: the app reads its record as empty", out
        )

    def test_a_read_back_of_a_list_published_since_exits_1(self) -> None:
        code, _, out = self._run(
            {"!a:x": (_course(), _course(VALID_LIST, event_id="$teacher"))},
            commit=True,
        )
        self.assertEqual(code, 1)
        self.assertIn("its list is now $teacher, not the $new written", out)

    def test_refusals_are_reported_and_exit_1(self) -> None:
        for answer, said in (
            ((409, {"code": "teacher_list", "error": "x"}), "only Content Studio"),
            ((409, {"current_copy_event_id": "$t", "error": "x"}), "now $t"),
            ((200, {"can_do_list": {"built": False}}), "HTTP 200"),
            ((502, {"error": "cms down"}), "cms down"),
        ):
            with self.subTest(said):
                code, _, out = self._run(
                    {"!bad:x": _course({"version": 2})}, answer=answer
                )
                self.assertEqual(code, 1)
                self.assertIn(said, out)

    def test_a_record_with_no_event_id_is_reported_not_sent(self) -> None:
        code, posts, out = self._run({"!a:x": _course({}, event_id=None)})
        self.assertEqual((code, posts), (1, []))
        self.assertIn("no event id", out)

    def test_the_default_is_a_dry_run(self) -> None:
        _, posts, _ = self._run({"!a:x": _space()})
        self.assertTrue(posts[0]["dry_run"])

    def test_an_unreadable_or_unnamed_space_exits_1_and_sends_nothing(self) -> None:
        self.assertEqual(self._run({"!a:x": None})[:2], (1, []))
        self.assertEqual(self._run({"!a:x": _space(name="")})[:2], (1, []))

    def test_production_needs_confirmation(self) -> None:
        with mock.patch.dict(os.environ, {"MATRIX_ADMIN_TOKEN": "t"}):
            with self.assertRaises(SystemExit):
                script.main(["--homeserver", "https://matrix.pangea.chat"])

    def test_undo_out_is_passed_to_the_backfill(self) -> None:
        with (
            mock.patch.dict(os.environ, {"MATRIX_ADMIN_TOKEN": "t"}),
            mock.patch.object(script, "run", return_value=0) as run,
            mock.patch("builtins.open", mock.mock_open()),
            redirect_stdout(io.StringIO()),
        ):
            script.main(["--homeserver", HS, "--commit", "--undo-out", "u.txt"])
        self.assertIsNotNone(run.call_args.kwargs["undo_out"])


class TestReplaceListedRooms(unittest.TestCase):
    """--rooms: replace the lists the builder made from its newest rows only
    (pangeachat/.github#832), each only while its room still holds the list
    event named in the file."""

    def _run(
        self,
        file_text: str,
        rooms: Dict[str, Optional[List[Dict[str, Any]]]],
        commit: bool = False,
        answer: tuple = (
            200,
            {
                "can_do_list": {
                    "built": True,
                    "current_activities": 400,
                    "rebuilt_activities": 292,
                    "current_outside_selection": 216,
                }
            },
        ),
    ) -> tuple:
        posts: List[Dict[str, Any]] = []

        def call(url: str, token: str, body: Optional[Dict[str, Any]] = None) -> tuple:
            if body is not None:
                posts.append(body)
                return answer
            room = next(
                r for r in rooms if r.replace("!", "%21").replace(":", "%3A") in url
            )
            state = rooms[room]
            return (200, {"state": state}) if state is not None else (500, {})

        out = io.StringIO()
        with (
            mock.patch.object(script, "_call", side_effect=call),
            mock.patch.object(
                script, "walk_spaces", side_effect=AssertionError("no walk")
            ),
            mock.patch.object(script.time, "sleep"),
            redirect_stdout(out),
        ):
            code = script.run_replace(HS, "t", script.parse_rooms(file_text), commit)
        return code, posts, out.getvalue()

    def test_the_rooms_file_names_a_room_and_its_list_event(self) -> None:
        self.assertEqual(
            script.parse_rooms("# built since the switch\n!a:x $e1\n\n!b:x  $e2\n"),
            [("!a:x", "$e1"), ("!b:x", "$e2")],
        )
        for bad in ("!a:x", "a:x $e1", "!a:x e1", "!a:x $e1 extra"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                script.parse_rooms(bad)

    def test_each_listed_room_is_sent_a_replacement_of_its_named_list(self) -> None:
        code, posts, out = self._run(
            "!a:x $e1\n", {"!a:x": _space("q1", has_list=True)}
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            posts,
            [
                {
                    "room_id": "!a:x",
                    "quest_id": "q1",
                    "expected_quest_id": "q1",
                    "title": "My class",
                    "description": "Mine",
                    "replace_copy_event_id": "$e1",
                    "dry_run": True,
                }
            ],
        )
        # What changes, per room, before anything is written.
        self.assertIn(
            "!a:x: quest q1: 400 activities now, 292 rebuilt, 216 outside", out
        )

    def test_commit_writes(self) -> None:
        _, posts, _ = self._run(
            "!a:x $e1\n", {"!a:x": _space("q1", has_list=True)}, commit=True
        )
        self.assertFalse(posts[0]["dry_run"])

    def test_a_list_published_since_is_reported_and_exits_1(self) -> None:
        refused = (
            409,
            {
                "error": "The course's Can-Do list is not the one named",
                "current_copy_event_id": "$teacher",
            },
        )
        code, _, out = self._run(
            "!a:x $e1\n", {"!a:x": _space("q1", has_list=True)}, answer=refused
        )
        self.assertEqual(code, 1)
        self.assertIn("published over", out)

    def test_an_unreadable_room_or_one_with_no_quest_sends_nothing(self) -> None:
        code, posts, _ = self._run(
            "!a:x $e1\n!b:x $e2\n", {"!a:x": None, "!b:x": _space(None)}
        )
        self.assertEqual((code, posts), (1, []))


_MERGED = (
    200,
    {
        "can_do_list": {
            "built": True,
            "missions": 2,
            "current_activities": 278,
            "rebuilt_activities": 35,
            "current_outside_selection": 243,
            "entries": [
                {
                    "lo_id": "lo-a",
                    "status": "follows_quest",
                    "shown_before": 30,
                    "shown_after": 4,
                    "moved_to_removed": 26,
                    "back_to_shown": 0,
                    "removed_after": 26,
                    "note": "course_kept",
                    "shows_none": False,
                },
                {
                    "lo_id": "lo-gone",
                    "status": "quest_empty",
                    "shown_before": 2,
                    "shown_after": 2,
                    "moved_to_removed": 0,
                    "back_to_shown": 0,
                    "removed_after": 0,
                    "note": None,
                    "shows_none": False,
                },
                {
                    "lo_id": "lo-own",
                    "status": "course_only",
                    "shown_before": 3,
                    "shown_after": 3,
                    "moved_to_removed": 0,
                    "back_to_shown": 0,
                    "removed_after": 0,
                    "note": None,
                    "shows_none": False,
                },
            ],
            "lost": [],
            "nothing_lost": True,
            "totals": {
                "entries": 3,
                "shown_before": 5,
                "shown_after": 7,
                "moved_to_removed": 26,
                "empty_before": 1,
                "empty_after": 1,
            },
        }
    },
)


def _with_list_event(
    events: List[Dict[str, Any]], event_id: str
) -> List[Dict[str, Any]]:
    return [
        {**e, "event_id": event_id} if e["type"] == "pangea.course_missions" else e
        for e in events
    ]


class TestReplaceKeepingProgress(unittest.TestCase):
    """--rooms --keep-progress: follow the trimmed quest, keep every credited
    id, refuse a teacher's list unless the room is named, and leave an undo
    line for every room written."""

    def _run(
        self,
        file_text: str,
        rooms: Dict[str, List[List[Dict[str, Any]]]],
        answer: tuple = _MERGED,
        commit: bool = False,
        allow: frozenset = frozenset(),
    ) -> tuple:
        posts: List[Dict[str, Any]] = []
        reads: Dict[str, int] = {}

        def call(url: str, token: str, body: Optional[Dict[str, Any]] = None) -> tuple:
            if body is not None:
                posts.append(body)
                return answer
            room = next(
                r for r in rooms if r.replace("!", "%21").replace(":", "%3A") in url
            )
            n = reads.get(room, 0)
            reads[room] = n + 1
            return (200, {"state": rooms[room][min(n, len(rooms[room]) - 1)]})

        out = io.StringIO()
        undo = io.StringIO()
        with (
            mock.patch.object(script, "_call", side_effect=call),
            mock.patch.object(script.time, "sleep"),
            redirect_stdout(out),
        ):
            code = script.run_replace(
                HS,
                "t",
                script.parse_rooms(file_text),
                commit,
                keep_progress=True,
                allow_teacher_list=allow,
                undo_out=undo,
            )
        return code, posts, out.getvalue(), undo.getvalue()

    def test_each_entry_is_reported_and_nothing_lost_is_said(self) -> None:
        before = _with_list_event(_space("q1", has_list=True), "$e1")
        code, posts, out, _ = self._run("!a:x $e1\n", {"!a:x": [before]})

        self.assertEqual(code, 0)
        self.assertTrue(posts[0]["keep_progress"])
        self.assertNotIn("allow_teacher_list", posts[0])
        self.assertIn("!a:x: quest q1: 2 Can-Dos, nothing lost", out)
        self.assertIn(
            "as the app shows it: 5 activities shown -> 7, 26 moved to removed, "
            "Can-Dos showing nothing 1 -> 1",
            out,
        )
        self.assertIn(
            "lo-a: follows_quest, list names 30 -> shows 4, 26 moved to removed, "
            "0 shown again, 26 removed in all, note course_kept",
            out,
        )
        self.assertIn("lo-gone: EMPTY, the quest lists nothing", out)
        self.assertIn("lo-own: course_only, the quest no longer has this Can-Do", out)

    def test_a_loss_is_printed_and_never_called_nothing_lost(self) -> None:
        lossy = (
            409,
            {
                "error": "Following the quest would lose part of the course's list",
                "code": "would_lose",
                "lost": ["lo-a: due_at changed"],
            },
        )
        before = _with_list_event(_space("q1", has_list=True), "$e1")
        code, _, out, _ = self._run("!a:x $e1\n", {"!a:x": [before]}, answer=lossy)

        self.assertEqual(code, 1)
        self.assertNotIn("nothing lost", out)
        self.assertIn("lo-a: due_at changed", out)

    def test_a_teachers_list_is_refused_unless_its_room_is_named(self) -> None:
        refused = (
            409,
            {"error": "published by a teacher", "code": "teacher_list"},
        )
        before = _with_list_event(_space("q1", has_list=True), "$e1")
        code, _, out, _ = self._run("!a:x $e1\n", {"!a:x": [before]}, answer=refused)
        self.assertEqual(code, 1)
        self.assertIn("!a:x: refused, a teacher published this list", out)

        _, posts, _, _ = self._run(
            "!a:x $e1\n", {"!a:x": [before]}, allow=frozenset({"!a:x"})
        )
        self.assertTrue(posts[0]["allow_teacher_list"])

    def test_a_commit_leaves_an_undo_line_naming_the_new_and_old_lists(
        self,
    ) -> None:
        before = _with_list_event(_space("q1", has_list=True), "$e1")
        # A teacher publishes right after the write: the undo line still names
        # the list the server wrote, never the room's latest one (Codex).
        teacher = _with_list_event(_space("q1", has_list=True), "$teacher")
        written = (200, {**_MERGED[1], "can_do_list_event_id": "$merged"})
        _, _, out, undo = self._run(
            "!a:x $e1\n", {"!a:x": [before, teacher]}, answer=written, commit=True
        )

        self.assertEqual(undo, "!a:x $merged $e1\n")
        self.assertIn("undo: !a:x $merged $e1", out)

    def test_a_commit_the_server_names_no_event_for_needs_a_look(self) -> None:
        before = _with_list_event(_space("q1", has_list=True), "$e1")
        code, _, out, undo = self._run("!a:x $e1\n", {"!a:x": [before]}, commit=True)

        self.assertEqual((code, undo), (1, ""))
        self.assertIn("the server named no list event", out)


class TestUndo(unittest.TestCase):
    """--undo: write each room's earlier list back, only while the room still
    holds the list the file names."""

    def test_the_undo_file_names_the_current_and_the_earlier_list(self) -> None:
        self.assertEqual(
            script.parse_undo("# from the run\n!a:x $merged $e1\n"),
            [("!a:x", "$merged", "$e1")],
        )
        for bad in ("!a:x $merged", "!a:x merged $e1", "!a:x $m $e1 extra"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                script.parse_undo(bad)

    def test_each_room_is_sent_a_restore_of_its_earlier_list(self) -> None:
        posts: List[Dict[str, Any]] = []
        restored = (
            200,
            {"can_do_list": {"restored": "$e1", "previous_revision": 2, "revision": 3}},
        )

        def call(url: str, token: str, body: Optional[Dict[str, Any]] = None) -> tuple:
            if body is not None:
                posts.append(body)
                return restored
            return (200, {"state": _space("q1", has_list=True)})

        out = io.StringIO()
        with (
            mock.patch.object(script, "_call", side_effect=call),
            mock.patch.object(script.time, "sleep"),
            redirect_stdout(out),
        ):
            code = script.run_undo(HS, "t", [("!a:x", "$merged", "$e1")], False)

        self.assertEqual(code, 0)
        self.assertEqual(
            posts,
            [
                {
                    "room_id": "!a:x",
                    "quest_id": "q1",
                    "expected_quest_id": "q1",
                    "title": "My class",
                    "description": "Mine",
                    "replace_copy_event_id": "$merged",
                    "restore_copy_event_id": "$e1",
                    "dry_run": True,
                }
            ],
        )
        self.assertIn(
            "!a:x: $e1 restored over $merged, revision 2 -> 3", out.getvalue()
        )


if __name__ == "__main__":
    unittest.main()
