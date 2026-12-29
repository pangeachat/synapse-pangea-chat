"""Unit tests for the course-space Can-Do migration's rewrite rules
(migrate_course_can_dos.py's docstring)."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest import mock

from synapse.util.frozenutils import freeze

from synapse_pangea_chat.migrate_course_can_dos import (
    migrate_course_can_dos as migration,
)
from synapse_pangea_chat.migrate_course_can_dos.migrate_course_can_dos import (
    COPY,
    MAX_NOTE_UTF16,
    PINS,
    PINS_KEY,
    copy_problem,
    join_notes,
    parse_can_do_map,
    parse_request,
    plan_space,
    rewrite_copy,
    rewrite_pins,
    utf16_len,
)

# Old A1/A2/B1 Can-Dos of one family, and a second family's old row.
MAP = {"a1": "M", "a2": "M", "b1": "M", "z1": "Z"}


def _copy(
    missions: List[Dict[str, Any]], removed: Optional[List[Dict[str, Any]]] = None
) -> Dict[str, Any]:
    content: Dict[str, Any] = {"version": 1, "revision": 4, "missions": missions}
    if removed is not None:
        content["removed_missions"] = removed
    return content


def _ids(content: Dict[str, Any]) -> List[str]:
    return [entry["lo_id"] for entry in content["missions"]]


class TestRewriteCopy(unittest.TestCase):
    def test_ids_are_replaced_and_every_other_field_kept(self) -> None:
        content: Dict[str, Any] = {
            "version": 1,
            "revision": 4,
            "time_zone": "Europe/Madrid",
            "start_date": "2026-09-01",
            "holidays": ["2026-10-12"],
            "studio_field": {"kept": True},
            "missions": [
                {
                    "lo_id": "a1",
                    "activity_ids": ["x", "y"],
                    "removed_activity_ids": ["w"],
                    "deleted_activity_ids": ["w"],
                    "note": "Unit 3",
                    "due_at": "2026-09-10T21:00:00Z",
                    "city": {"name": "Madrid", "lat_e6": 1, "lng_e6": 2},
                    "future": 1,
                },
                {"lo_id": "keep", "activity_ids": ["k"]},
            ],
        }
        rewrite = rewrite_copy(content, MAP)

        assert rewrite.content is not None
        self.assertEqual(
            rewrite.content,
            {
                **content,
                "revision": 5,
                "missions": [
                    {**content["missions"][0], "lo_id": "M"},
                    content["missions"][1],
                ],
            },
        )
        self.assertEqual(rewrite.report["ids_changed"], 1)
        self.assertEqual(rewrite.report["combined"], [])
        # The input is not changed.
        self.assertEqual(content["missions"][0]["lo_id"], "a1")
        self.assertEqual(content["revision"], 4)

    def test_a_copy_without_old_ids_is_unchanged(self) -> None:
        rewrite = rewrite_copy(_copy([{"lo_id": "M", "activity_ids": []}]), MAP)

        self.assertIsNone(rewrite.content)
        self.assertEqual(rewrite.report["ids_changed"], 0)

    def test_neighbours_merge_into_one_span_with_the_last_date(self) -> None:
        rewrite = rewrite_copy(
            _copy(
                [
                    {"lo_id": "before", "activity_ids": []},
                    {
                        "lo_id": "a1",
                        "activity_ids": ["x", "y"],
                        "due_at": "2026-09-10T21:00:00Z",
                    },
                    {
                        "lo_id": "a2",
                        "activity_ids": ["y", "z"],
                        "due_at": "2026-09-17T21:00:00Z",
                    },
                    {"lo_id": "after", "activity_ids": []},
                ]
            ),
            MAP,
        )

        assert rewrite.content is not None
        self.assertEqual(_ids(rewrite.content), ["before", "M", "after"])
        merged = rewrite.content["missions"][1]
        self.assertEqual(merged["activity_ids"], ["x", "y", "z"])
        self.assertEqual(merged["due_at"], "2026-09-17T21:00:00Z")
        self.assertEqual(
            rewrite.report["combined"],
            [
                {
                    "lo_id": "M",
                    "from": ["a1", "a2"],
                    "slots_given_up": [],
                    "due_dates_dropped": 1,
                    "cities_dropped": 0,
                    "fields_dropped": [],
                    "hidden_now_shown": 0,
                }
            ],
        )

    def test_a_later_occurrence_gives_up_its_slot(self) -> None:
        rewrite = rewrite_copy(
            _copy(
                [
                    {
                        "lo_id": "a1",
                        "activity_ids": ["x"],
                        "due_at": "2026-09-10T21:00:00Z",
                    },
                    {"lo_id": "between", "activity_ids": ["q"]},
                    {
                        "lo_id": "b1",
                        "activity_ids": ["v", "x"],
                        "removed_activity_ids": ["u"],
                        "due_at": "2026-10-01T21:00:00Z",
                    },
                ]
            ),
            MAP,
        )

        assert rewrite.content is not None
        self.assertEqual(_ids(rewrite.content), ["M", "between"])
        merged = rewrite.content["missions"][0]
        self.assertEqual(merged["activity_ids"], ["x", "v"])
        self.assertEqual(merged["removed_activity_ids"], ["u"])
        # The first keeps its own date; the far one's date leaves with its slot.
        self.assertEqual(merged["due_at"], "2026-09-10T21:00:00Z")
        self.assertEqual(
            rewrite.report["combined"],
            [
                {
                    "lo_id": "M",
                    "from": ["a1", "b1"],
                    "slots_given_up": ["b1"],
                    "due_dates_dropped": 1,
                    "cities_dropped": 0,
                    "fields_dropped": [],
                    "hidden_now_shown": 0,
                }
            ],
        )

    def test_a_span_and_a_far_occurrence_together(self) -> None:
        rewrite = rewrite_copy(
            _copy(
                [
                    {"lo_id": "a1", "activity_ids": ["x"], "due_at": "D1"},
                    {"lo_id": "a2", "activity_ids": ["y"], "due_at": "D2"},
                    {"lo_id": "z1", "activity_ids": ["q"]},
                    {"lo_id": "b1", "activity_ids": ["v"], "due_at": "D3"},
                ]
            ),
            MAP,
        )

        assert rewrite.content is not None
        self.assertEqual(_ids(rewrite.content), ["M", "Z"])
        merged = rewrite.content["missions"][0]
        self.assertEqual(merged["activity_ids"], ["x", "y", "v"])
        self.assertEqual(merged["due_at"], "D2")
        self.assertEqual(rewrite.report["combined"][0]["slots_given_up"], ["b1"])

    def test_a_span_ending_undated_keeps_the_latest_date_in_it(self) -> None:
        rewrite = rewrite_copy(
            _copy(
                [
                    {"lo_id": "a1", "activity_ids": [], "due_at": "D1"},
                    {"lo_id": "a2", "activity_ids": []},
                ]
            ),
            MAP,
        )

        assert rewrite.content is not None
        self.assertEqual(rewrite.content["missions"][0]["due_at"], "D1")

    def test_shown_wins_over_hidden_and_deleted_stays_within_hidden(self) -> None:
        rewrite = rewrite_copy(
            _copy(
                [
                    {
                        "lo_id": "a1",
                        "activity_ids": ["x"],
                        "removed_activity_ids": ["y", "d"],
                        "deleted_activity_ids": ["d"],
                    },
                    {
                        "lo_id": "a2",
                        "activity_ids": ["y"],
                        "removed_activity_ids": ["x", "e"],
                        "deleted_activity_ids": ["x"],
                    },
                ]
            ),
            MAP,
        )

        assert rewrite.content is not None
        merged = rewrite.content["missions"][0]
        self.assertEqual(merged["activity_ids"], ["x", "y"])
        self.assertEqual(merged["removed_activity_ids"], ["d", "e"])
        self.assertEqual(merged["deleted_activity_ids"], ["d"])
        self.assertIsNone(copy_problem(rewrite.content))

    def test_notes_join_and_city_comes_from_the_first_that_has_one(self) -> None:
        city = {"name": "Lima", "lat_e6": 1, "lng_e6": 2}
        rewrite = rewrite_copy(
            _copy(
                [
                    {"lo_id": "a1", "activity_ids": [], "note": "Unit 3 "},
                    {"lo_id": "a2", "activity_ids": [], "note": "  "},
                    {"lo_id": "b1", "activity_ids": [], "note": "Unit 3", "city": city},
                    {"lo_id": "z1", "activity_ids": [], "note": "Menus"},
                ]
            ),
            {**MAP, "z1": "M"},
        )

        assert rewrite.content is not None
        merged = rewrite.content["missions"][0]
        self.assertEqual(merged["note"], "Unit 3 / Menus")
        self.assertEqual(merged["city"], city)
        self.assertEqual(rewrite.report["notes_trimmed"], [])

    def test_a_joined_note_over_the_limit_keeps_the_first_and_logs_the_rest(
        self,
    ) -> None:
        first, second, third = "A" * 200, "B" * 100, "C" * 10
        rewrite = rewrite_copy(
            _copy(
                [
                    {"lo_id": "a1", "activity_ids": [], "note": first},
                    {"lo_id": "a2", "activity_ids": [], "note": second},
                    {"lo_id": "b1", "activity_ids": [], "note": third},
                ]
            ),
            MAP,
        )

        assert rewrite.content is not None
        self.assertEqual(rewrite.content["missions"][0]["note"], first + " (+2 more)")
        # Lengths and counts only: the report leaves the server.
        self.assertEqual(
            rewrite.report["notes_trimmed"],
            [
                {
                    "lo_id": "M",
                    "kept_length": 210,
                    "dropped_count": 2,
                    "dropped_length": 110,
                }
            ],
        )

    def test_removed_missions_map_and_combine(self) -> None:
        rewrite = rewrite_copy(
            _copy(
                [{"lo_id": "keep", "activity_ids": ["k"]}],
                [
                    {"lo_id": "a1", "activity_ids": ["x", "h"], "shown_count": 1},
                    {"lo_id": "other", "activity_ids": [], "shown_count": 0},
                    {"lo_id": "a2", "activity_ids": ["y", "h", "x"], "shown_count": 1},
                    {"lo_id": "b1", "activity_ids": ["s", "t"], "shown_count": 0},
                ],
            ),
            MAP,
        )

        assert rewrite.content is not None
        self.assertEqual(
            rewrite.content["removed_missions"],
            [
                # What was shown at removal first (x, then y), then what was
                # hidden; x was hidden in a2 but shown in a1, so it stays shown.
                {
                    "lo_id": "M",
                    "activity_ids": ["x", "y", "h", "s", "t"],
                    "shown_count": 2,
                },
                {"lo_id": "other", "activity_ids": [], "shown_count": 0},
            ],
        )
        self.assertEqual(
            rewrite.report["removed_combined"],
            [{"lo_id": "M", "from": ["a1", "a2", "b1"]}],
        )
        self.assertIsNone(copy_problem(rewrite.content))

    def test_a_removed_can_do_the_course_still_shows_stays_hidden_there(
        self,
    ) -> None:
        rewrite = rewrite_copy(
            _copy(
                [{"lo_id": "a1", "activity_ids": ["x"], "removed_activity_ids": ["w"]}],
                [{"lo_id": "a2", "activity_ids": ["x", "r"], "shown_count": 2}],
            ),
            MAP,
        )

        assert rewrite.content is not None
        self.assertEqual(
            rewrite.content["missions"],
            [{"lo_id": "M", "activity_ids": ["x"], "removed_activity_ids": ["w", "r"]}],
        )
        self.assertNotIn("removed_missions", rewrite.content)
        self.assertEqual(
            rewrite.report["removed_into_missions"],
            [{"lo_id": "M", "from": ["a2"], "activities_hidden": 1}],
        )

    def test_every_rewrite_passes_the_apps_parse(self) -> None:
        missions = [
            {"lo_id": lo, "activity_ids": [lo + "-x"], "note": "N" * 280}
            for lo in ("a1", "z1", "a2", "b1")
        ]
        rewrite = rewrite_copy(_copy(missions), MAP)

        assert rewrite.content is not None
        self.assertIsNone(copy_problem(rewrite.content))
        self.assertEqual(_ids(rewrite.content), ["M", "Z"])


# Each Can-Do's statement by row id: the old ones, and the merged ones so a
# statement that only repeats its merged Can-Do is recognised.
STATEMENTS = {
    "a1": "Can order food at a market.",
    "a2": "Can ask what something costs.",
    "b1": "Can bargain politely.",
    "z1": "Can read a menu.",
    "M": "Can buy food and drink.",
    "Z": "Can read a menu",
}


class TestOldWordingNotes(unittest.TestCase):
    """Where an entry has no note, the old Can-Do's wording becomes one, by
    the rule the quests follow (Will, 2026-11-13)."""

    def test_a_moved_entry_without_a_note_gains_its_old_statement(self) -> None:
        rewrite = rewrite_copy(
            _copy([{"lo_id": "a1", "activity_ids": ["x"]}]), MAP, STATEMENTS
        )

        assert rewrite.content is not None
        self.assertEqual(
            rewrite.content["missions"],
            [
                {
                    "lo_id": "M",
                    "activity_ids": ["x"],
                    "note": "Can order food at a market.",
                }
            ],
        )
        self.assertEqual(
            rewrite.report["notes_added"],
            [{"lo_id": "M", "note": "Can order food at a market.", "from": ["a1"]}],
        )

    def test_a_teachers_note_is_left_exactly_as_it_is(self) -> None:
        rewrite = rewrite_copy(
            _copy([{"lo_id": "a1", "activity_ids": [], "note": " Unit 3 "}]),
            MAP,
            STATEMENTS,
        )

        assert rewrite.content is not None
        self.assertEqual(rewrite.content["missions"][0]["note"], " Unit 3 ")
        self.assertEqual(rewrite.report["notes_added"], [])

    def test_combined_entries_join_their_statements_in_entry_order(self) -> None:
        rewrite = rewrite_copy(
            _copy(
                [
                    {"lo_id": "b1", "activity_ids": []},
                    {"lo_id": "a1", "activity_ids": [], "note": "   "},
                ]
            ),
            MAP,
            STATEMENTS,
        )

        assert rewrite.content is not None
        self.assertEqual(
            rewrite.content["missions"][0]["note"],
            "Can bargain politely. / Can order food at a market.",
        )
        self.assertEqual(rewrite.report["notes_added"][0]["from"], ["b1", "a1"])

    def test_a_mix_keeps_the_teachers_notes_and_adds_no_old_wording(self) -> None:
        rewrite = rewrite_copy(
            _copy(
                [
                    {"lo_id": "a1", "activity_ids": []},
                    {"lo_id": "a2", "activity_ids": [], "note": "Unit 3"},
                    {"lo_id": "b1", "activity_ids": []},
                ]
            ),
            MAP,
            STATEMENTS,
        )

        assert rewrite.content is not None
        self.assertEqual(rewrite.content["missions"][0]["note"], "Unit 3")
        self.assertEqual(rewrite.report["notes_added"], [])

    def test_only_old_can_dos_this_course_lists_give_wording(self) -> None:
        # The entry already on the merged Can-Do and the removed old one add
        # nothing; neither is an old Can-Do this course shows.
        rewrite = rewrite_copy(
            _copy(
                [
                    {"lo_id": "M", "activity_ids": ["m"]},
                    {"lo_id": "a2", "activity_ids": ["x"]},
                ],
                removed=[{"lo_id": "b1", "activity_ids": ["r"], "shown_count": 1}],
            ),
            MAP,
            STATEMENTS,
        )

        assert rewrite.content is not None
        self.assertEqual(
            rewrite.content["missions"][0]["note"], "Can ask what something costs."
        )

    def test_a_statement_repeating_the_merged_can_dos_is_not_written(self) -> None:
        # Compared as the quest step compares: case, outer space and a final
        # full stop do not count.
        rewrite = rewrite_copy(
            _copy([{"lo_id": "z1", "activity_ids": []}]),
            MAP,
            {**STATEMENTS, "z1": " can read a MENU. "},
        )

        assert rewrite.content is not None
        self.assertNotIn("note", rewrite.content["missions"][0])
        self.assertEqual(rewrite.report["notes_added"], [])

    def test_an_old_can_do_with_no_statement_gives_no_wording(self) -> None:
        # The operator leaves out the Can-Dos on the quest step's no-note list.
        statements = {k: v for k, v in STATEMENTS.items() if k != "a1"}
        rewrite = rewrite_copy(
            _copy(
                [
                    {"lo_id": "a1", "activity_ids": []},
                    {"lo_id": "a2", "activity_ids": []},
                ]
            ),
            MAP,
            statements,
        )

        assert rewrite.content is not None
        self.assertEqual(
            rewrite.content["missions"][0]["note"], "Can ask what something costs."
        )
        self.assertEqual(rewrite.report["no_statement"], ["a1"])

    def test_long_wording_is_cut_by_the_same_rule_and_reported(self) -> None:
        long = {**STATEMENTS, "a1": "A" * 200, "a2": "B" * 100}
        rewrite = rewrite_copy(
            _copy(
                [
                    {"lo_id": "a1", "activity_ids": []},
                    {"lo_id": "a2", "activity_ids": []},
                ]
            ),
            MAP,
            long,
        )

        assert rewrite.content is not None
        note = rewrite.content["missions"][0]["note"]
        self.assertEqual(note, "A" * 200 + " (+1 more)")
        self.assertLessEqual(utf16_len(note), MAX_NOTE_UTF16)
        self.assertEqual(
            rewrite.report["notes_trimmed"],
            [
                {
                    "lo_id": "M",
                    "kept_length": 210,
                    "dropped_count": 1,
                    "dropped_length": 100,
                }
            ],
        )
        self.assertIsNone(copy_problem(rewrite.content))

    def test_without_statements_no_note_is_written(self) -> None:
        rewrite = rewrite_copy(_copy([{"lo_id": "a1", "activity_ids": []}]), MAP)

        assert rewrite.content is not None
        self.assertNotIn("note", rewrite.content["missions"][0])
        self.assertEqual(rewrite.report["notes_added"], [])

    def test_a_second_run_changes_nothing(self) -> None:
        first = rewrite_copy(
            _copy(
                [
                    {"lo_id": "a1", "activity_ids": []},
                    {"lo_id": "a2", "activity_ids": []},
                ]
            ),
            MAP,
            STATEMENTS,
        )
        assert first.content is not None

        second = rewrite_copy(first.content, MAP, STATEMENTS)

        self.assertIsNone(second.content)
        self.assertEqual(second.report["notes_added"], [])

    def test_the_plan_reports_how_many_entries_gain_a_note(self) -> None:
        plan = plan_space(
            _state(
                copy=_event(
                    "$c",
                    "@teacher:x",
                    _copy(
                        [
                            {"lo_id": "a1", "activity_ids": []},
                            {"lo_id": "z1", "activity_ids": [], "note": "Menus"},
                        ]
                    ),
                )
            ),
            MAP,
            STATEMENTS,
        )

        self.assertEqual(plan.answer[COPY]["outcome"], "rewrite")
        self.assertEqual(len(plan.answer[COPY]["notes_added"]), 1)
        self.assertEqual(plan.answer[COPY]["notes_added"][0]["lo_id"], "M")


class TestJoinNotes(unittest.TestCase):
    def test_none_and_blank_give_no_note(self) -> None:
        self.assertEqual(join_notes([None, "", "  "]), (None, []))

    def test_a_single_note_is_kept_as_written(self) -> None:
        self.assertEqual(join_notes([" Unit 3 ", None]), (" Unit 3 ", []))

    def test_a_long_first_note_is_cut_to_fit_with_the_count(self) -> None:
        note, dropped = join_notes(["A" * 280, "B"])

        assert note is not None
        self.assertEqual(utf16_len(note), MAX_NOTE_UTF16)
        self.assertTrue(note.endswith("… (+1 more)"))
        kept = note[: -len("… (+1 more)")]
        self.assertEqual(dropped, ["A" * (280 - len(kept)), "B"])

    def test_the_limit_counts_utf16_units_as_the_app_does(self) -> None:
        emoji = "\U0001f600"  # two UTF-16 units, one Python character
        note, _ = join_notes([emoji * 140, "B"])

        assert note is not None
        # 134 whole emoji, the ellipsis and the count: 279 units, 145 characters.
        self.assertEqual(note, emoji * 134 + "… (+1 more)")
        self.assertEqual(utf16_len(note), 279)


class TestRewritePins(unittest.TestCase):
    def test_keys_are_renamed_and_other_fields_kept(self) -> None:
        content: Dict[str, Any] = {
            "enabled": True,
            "xp_to_complete_objective": 40,
            "activities_to_unlock_topic": None,
            "unknown": "kept",
            PINS_KEY: {"a1": ["x", "y"], "keep": ["k"], "a2": ["z", "x"], "z1": []},
        }
        rewrite = rewrite_pins(content, MAP)

        assert rewrite.content is not None
        self.assertEqual(
            rewrite.content,
            {
                **content,
                PINS_KEY: {"M": ["x", "y", "z"], "keep": ["k"], "Z": []},
            },
        )
        self.assertEqual(rewrite.report["keys_changed"], 3)
        self.assertEqual(
            rewrite.report["pooled"], [{"lo_id": "M", "from": ["a1", "a2"]}]
        )
        self.assertEqual(content[PINS_KEY]["a1"], ["x", "y"])

    def test_no_old_keys_or_no_pins_is_unchanged(self) -> None:
        contents: List[Dict[str, Any]] = [
            {"enabled": False},
            {PINS_KEY: None},
            {PINS_KEY: {"M": ["x"]}},
        ]
        for content in contents:
            with self.subTest(content=content):
                self.assertIsNone(rewrite_pins(content, MAP).content)


class TestCopyProblem(unittest.TestCase):
    def test_what_the_app_refuses_is_named(self) -> None:
        good = _copy([{"lo_id": "a1", "activity_ids": ["x"]}])
        self.assertIsNone(copy_problem(good))
        bad: List[Any] = [
            None,
            {**good, "version": True},
            {**good, "version": 2},
            {**good, "revision": 0},
            {**good, "time_zone": ""},
            _copy([{"lo_id": "a1", "activity_ids": []}] * 2),
            _copy([{"lo_id": "a1"}]),
            _copy([{"lo_id": "a1", "activity_ids": [1]}]),
            _copy([{"lo_id": "a1", "activity_ids": [], "note": "N" * 281}]),
            _copy([], [{"lo_id": "a1", "activity_ids": ["x"], "shown_count": 2}]),
            _copy([], [{"lo_id": "a1", "activity_ids": ["x"]}]),
        ]
        for content in bad:
            with self.subTest(content=content):
                self.assertIsNotNone(copy_problem(content))


class TestParsing(unittest.TestCase):
    def test_the_map_is_one_hop_of_ids(self) -> None:
        self.assertEqual(parse_can_do_map({"a": "b"}), ({"a": "b"}, None))
        values: List[Any] = [None, {}, {"a": ""}, {"a": 1}, {"a": "b", "b": "c"}]
        for value in [*values, {"a": "a"}]:
            with self.subTest(value=value):
                self.assertIsNone(parse_can_do_map(value)[0])

    def test_a_write_needs_what_its_dry_run_read(self) -> None:
        base = {"room_id": "!r:x", "can_do_map": {"a": "b"}}
        dry, error = parse_request({**base, "dry_run": True})
        assert dry is not None, error
        self.assertIsNone(dry.expected)

        self.assertIsNone(parse_request(base)[0])
        self.assertIsNone(parse_request({**base, "expected": {COPY: "$e"}})[0])
        write, error = parse_request({**base, "expected": {COPY: "$e", PINS: None}})
        assert write is not None, error
        self.assertEqual(write.expected, {COPY: "$e", PINS: None})
        self.assertFalse(write.dry_run)

        self.assertIsNone(parse_request({**base, "room_id": "r"})[0])
        self.assertIsNone(parse_request({**base, "dry_run": "yes"})[0])

    def test_statements_are_an_optional_object_of_id_to_text(self) -> None:
        base = {"room_id": "!r:x", "can_do_map": {"a": "b"}, "dry_run": True}
        req, error = parse_request(base)
        assert req is not None, error
        self.assertEqual(req.statements, {})

        req, error = parse_request({**base, "statements": {"a": "Can order."}})
        assert req is not None, error
        self.assertEqual(req.statements, {"a": "Can order."})

        values: List[Any] = [[], "a", {"a": 1}, {"": "x"}, {"a": "x" * 2001}]
        for value in values:
            with self.subTest(value=value):
                self.assertIsNone(parse_request({**base, "statements": value})[0])


def _event(event_id: str, sender: str, content: Dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        event_id=event_id, sender=sender, content=content, room_id="!r:x"
    )


def _state(**events: SimpleNamespace) -> Dict[Any, Any]:
    state: Dict[Any, Any] = {
        ("m.room.power_levels", ""): SimpleNamespace(
            content={"users": {"@teacher:x": 100, "@student:x": 0}}
        ),
    }
    if "copy" in events:
        state[("pangea.course_missions", "")] = events["copy"]
    if "mode" in events:
        state[("pangea.teacher_mode", "")] = events["mode"]
    return state


class TestPlanSpace(unittest.TestCase):
    def test_neither_event_means_nothing_to_rewrite(self) -> None:
        plan = plan_space(_state(), MAP)

        self.assertEqual(plan.writes, [])
        self.assertEqual(plan.answer["expected"], {COPY: None, PINS: None})
        self.assertIsNone(plan.answer[COPY])
        self.assertIsNone(plan.answer[PINS])

    def test_copy_first_then_pins(self) -> None:
        plan = plan_space(
            _state(
                copy=_event(
                    "$c", "@teacher:x", _copy([{"lo_id": "a1", "activity_ids": []}])
                ),
                mode=_event("$m", "@teacher:x", {PINS_KEY: {"a1": ["x"]}}),
            ),
            MAP,
        )

        self.assertEqual(
            [event_type for event_type, _ in plan.writes],
            ["pangea.course_missions", "pangea.teacher_mode"],
        )
        self.assertEqual(plan.answer["expected"], {COPY: "$c", PINS: "$m"})
        self.assertEqual(plan.answer[COPY]["outcome"], "rewrite")
        self.assertEqual(plan.answer[COPY]["revision"], 4)
        self.assertEqual(plan.answer[COPY]["new_revision"], 5)
        self.assertEqual(plan.answer[PINS]["outcome"], "rewrite")

    def test_frozen_event_content_is_read_like_plain_json(self) -> None:
        # With a check_event_allowed callback registered (blocked_join_gate),
        # Synapse freezes events: lists arrive as tuples.
        plan = plan_space(
            _state(
                copy=_event(
                    "$c",
                    "@teacher:x",
                    freeze(_copy([{"lo_id": "a1", "activity_ids": ["x"]}])),
                ),
                mode=_event(
                    "$m",
                    "@teacher:x",
                    freeze({PINS_KEY: {"a1": ["x"], "a2": ["y"]}}),
                ),
            ),
            MAP,
        )

        self.assertEqual(plan.answer[COPY]["outcome"], "rewrite")
        writes = dict(plan.writes)
        self.assertEqual(
            writes["pangea.course_missions"]["missions"],
            [{"lo_id": "M", "activity_ids": ["x"]}],
        )
        self.assertEqual(writes["pangea.teacher_mode"][PINS_KEY], {"M": ["x", "y"]})

    def test_a_copy_readers_ignore_is_left_alone(self) -> None:
        old_copy = _copy([{"lo_id": "a1", "activity_ids": []}])
        event = _event("$c", "@teacher:x", {**old_copy, "version": 9})
        plan = plan_space(_state(copy=event), MAP)
        self.assertEqual(plan.writes, [])
        self.assertEqual(plan.answer[COPY]["outcome"], "ignored_by_readers")
        self.assertEqual(plan.answer["expected"][COPY], "$c")

    def test_a_copy_whose_publisher_is_no_longer_an_admin_is_rewritten(self) -> None:
        # Readers show it, so its old ids move too (client#10313).
        event = _event("$c", "@left:x", _copy([{"lo_id": "a1", "activity_ids": []}]))
        plan = plan_space(_state(copy=event), MAP)
        self.assertEqual(plan.answer[COPY]["outcome"], "rewrite")


class TestDueAtParity(unittest.TestCase):
    """Audit finding 12: a due date the app cannot read makes the list one
    readers ignore, so the migration leaves it alone."""

    def _with(self, due_at: Any) -> Dict[str, Any]:
        return _copy([{"lo_id": "a1", "activity_ids": [], "due_at": due_at}])

    def test_instants_the_app_reads(self) -> None:
        for value in (
            "2026-09-10T21:00:00Z",
            "2026-09-10T21:00:00.123Z",
            "2026-09-10T21:00:00+02:00",
            "2026-09-10T21:00-0500",
            "20260910T210000Z",
            # Dart reads out-of-range fields and rolls them over.
            "2026-02-30T10:00:00Z",
            "2026-13-01T10:00:00Z",
            "2026-09-10T25:61:00Z",
            "2026-09-10T21Z",
            "2026-09-10T21:00:00 +02:00",
            "2026-09-10T21:00:00.1234567890Z",
            "+275760-09-13T00:00:00Z",
        ):
            with self.subTest(value=value):
                self.assertIsNone(copy_problem(self._with(value)))

    def test_text_the_app_refuses(self) -> None:
        for value in (
            "next Friday",
            "2026-09-10",
            "2026-09-10T21:00:00",
            "2026-09-10 21:00:00Z",
            "2026-09-10T21:00:00z",
            "2026-09-10T21:00:00Z\n",
            "2026-09-10T21:00:00+2",
            "\u0662026-09-10T21:00:00Z",
            "",
            "xT2026-09-10T21:00:00Z",
            # Past the last instant a Dart DateTime holds.
            "+275760-09-14T00:00:00Z",
            1,
        ):
            with self.subTest(value=value):
                self.assertIsNotNone(copy_problem(self._with(value)))

    def test_an_unreadable_date_leaves_the_list_and_its_old_ids(self) -> None:
        event = _event("$c", "@teacher:x", self._with("next Friday"))
        plan = plan_space(_state(copy=event), MAP)

        self.assertEqual(plan.writes, [])
        self.assertEqual(plan.answer[COPY]["outcome"], "ignored_by_readers")
        self.assertEqual(plan.answer[COPY]["old_ids_left"], 1)


class TestWhatCombiningDrops(unittest.TestCase):
    """Audit finding 6: behaviour unchanged, every drop counted."""

    def test_dates_cities_and_fields_combining_drops_are_counted(self) -> None:
        lima = {"name": "Lima", "lat_e6": 1, "lng_e6": 2}
        cusco = {"name": "Cusco", "lat_e6": 3, "lng_e6": 4}
        rewrite = rewrite_copy(
            _copy(
                [
                    {
                        "lo_id": "a1",
                        "activity_ids": ["x"],
                        "removed_activity_ids": ["y"],
                        "due_at": "2026-09-10T21:00:00Z",
                        "city": lima,
                        "extra": 1,
                    },
                    {
                        "lo_id": "a2",
                        "activity_ids": ["y"],
                        "due_at": "2026-09-17T21:00:00Z",
                        "extra": 2,
                        "more": True,
                    },
                    {"lo_id": "keep", "activity_ids": []},
                    {
                        "lo_id": "b1",
                        "activity_ids": [],
                        "due_at": "2026-10-01T21:00:00Z",
                        "city": cusco,
                    },
                ]
            ),
            MAP,
        )

        assert rewrite.content is not None
        merged = rewrite.content["missions"][0]
        self.assertEqual(merged["due_at"], "2026-09-17T21:00:00Z")
        self.assertEqual(merged["city"], lima)
        self.assertEqual(merged["extra"], 1)
        self.assertNotIn("more", merged)
        self.assertNotIn("removed_activity_ids", merged)
        [combined] = rewrite.report["combined"]
        self.assertEqual(combined["slots_given_up"], ["b1"])
        # The span's earlier date and the far occurrence's date.
        self.assertEqual(combined["due_dates_dropped"], 2)
        self.assertEqual(combined["cities_dropped"], 1)
        self.assertEqual(combined["fields_dropped"], ["extra", "more"])
        self.assertEqual(combined["hidden_now_shown"], 1)

    def test_nothing_dropped_counts_zero(self) -> None:
        rewrite = rewrite_copy(
            _copy(
                [
                    {"lo_id": "a1", "activity_ids": ["x"]},
                    {"lo_id": "a2", "activity_ids": ["y"]},
                ]
            ),
            MAP,
        )
        [combined] = rewrite.report["combined"]
        self.assertEqual(
            {k: combined[k] for k in ("due_dates_dropped", "cities_dropped")},
            {"due_dates_dropped": 0, "cities_dropped": 0},
        )
        self.assertEqual(combined["fields_dropped"], [])
        self.assertEqual(combined["hidden_now_shown"], 0)

    def test_a_removed_entry_folded_into_a_shown_one_is_counted(self) -> None:
        rewrite = rewrite_copy(
            _copy(
                [{"lo_id": "a1", "activity_ids": ["x"]}],
                [{"lo_id": "a2", "activity_ids": ["y", "z"], "shown_count": 1}],
            ),
            MAP,
        )
        self.assertEqual(
            rewrite.report["removed_into_missions"],
            [{"lo_id": "M", "from": ["a2"], "activities_hidden": 2}],
        )


class TestPinsDrops(unittest.TestCase):
    def test_a_sibling_the_course_lists_without_pins_is_counted(self) -> None:
        rewrite = rewrite_pins({PINS_KEY: {"a1": ["x"]}}, MAP, ["a1", "a2", "keep"])

        assert rewrite.content is not None
        self.assertEqual(rewrite.content[PINS_KEY], {"M": ["x"]})
        self.assertEqual(
            rewrite.report["unpinned_siblings"], [{"lo_id": "M", "from": ["a2"]}]
        )

    def test_pin_values_that_are_not_id_lists_are_counted(self) -> None:
        rewrite = rewrite_pins({PINS_KEY: {"a1": ["x"], "a2": "y", "b1": [1]}}, MAP)

        assert rewrite.content is not None
        self.assertEqual(rewrite.content[PINS_KEY], {"M": ["x"]})
        self.assertEqual(rewrite.report["pin_values_dropped"], 2)

    def test_pins_that_are_not_an_object_are_reported_unreadable(self) -> None:
        for pins in ([["a1", "x"]], "a1"):
            with self.subTest(pins=pins):
                plan = plan_space(
                    _state(mode=_event("$m", "@teacher:x", {PINS_KEY: pins})), MAP
                )
                self.assertEqual(plan.writes, [])
                self.assertEqual(plan.answer[PINS]["outcome"], "unreadable")


class TestMalformedCopiesBesidePins(unittest.TestCase):
    """Codex review: a list readers ignore never breaks the plan."""

    def test_a_malformed_list_is_left_and_valid_pins_still_move(self) -> None:
        mode = _event("$m", "@teacher:x", {PINS_KEY: {"a1": ["x"]}})
        contents: List[Any] = [
            {"version": 1, "revision": 2, "missions": 1},
            _copy([{"lo_id": [], "activity_ids": []}]),
            _copy([{"lo_id": {"a1": 1}, "activity_ids": []}]),
            ["not", "an", "object"],
        ]
        for content in contents:
            with self.subTest(content=content):
                plan = plan_space(
                    _state(copy=_event("$c", "@teacher:x", content), mode=mode), MAP
                )
                self.assertEqual(plan.answer[COPY]["outcome"], "ignored_by_readers")
                self.assertEqual(plan.answer[COPY]["old_ids_left"], 0)
                self.assertEqual(
                    [event_type for event_type, _ in plan.writes],
                    ["pangea.teacher_mode"],
                )


class TestReportDropped(unittest.TestCase):
    """Codex review: every loss counted in the answer reaches Sentry."""

    def test_activity_visibility_losses_are_reported(self) -> None:
        answer = {
            COPY: {
                "combined": [{"hidden_now_shown": 2}],
                "removed_into_missions": [{"lo_id": "M", "activities_hidden": 1}],
            },
            PINS: None,
        }
        with mock.patch.object(migration, "report") as report:
            migration._report_dropped("!r:x", answer)
        report.assert_called_once_with(
            "migrate_course_can_dos: combining left out teacher settings",
            room_id="!r:x",
            hidden_now_shown=2,
            removed_into_missions=1,
        )


VALID = frozenset({"M", "Z", "keep"})


class TestUnknownIds(unittest.TestCase):
    """Will, 2026-11-15: a Can-Do id that is no Can-Do on the environment is
    removed from course lists and pins, when the operator passes the
    environment's valid ids."""

    def test_unknown_entries_leave_the_list_and_are_reported(self) -> None:
        rewrite = rewrite_copy(
            _copy(
                [
                    {"lo_id": "keep", "activity_ids": ["k"]},
                    {
                        "lo_id": "gone",
                        "activity_ids": ["g1", "g2"],
                        "note": "Teacher words",
                        "due_at": "2026-09-10T21:00:00Z",
                    },
                    {"lo_id": "a1", "activity_ids": ["x"]},
                ],
                [{"lo_id": "lost", "activity_ids": ["l"], "shown_count": 1}],
            ),
            MAP,
            valid_ids=VALID,
        )

        assert rewrite.content is not None
        self.assertEqual(_ids(rewrite.content), ["keep", "M"])
        self.assertNotIn("removed_missions", rewrite.content)
        self.assertEqual(rewrite.content["revision"], 5)
        self.assertEqual(
            rewrite.report["unknown_removed"],
            [
                {
                    "lo_id": "gone",
                    "list": "missions",
                    "activities": 2,
                    "note": True,
                    "due_at": True,
                },
                {
                    "lo_id": "lost",
                    "list": "removed_missions",
                    "activities": 1,
                    "note": False,
                    "due_at": False,
                },
            ],
        )
        self.assertNotIn("Teacher words", repr(rewrite.report))
        self.assertIsNone(copy_problem(rewrite.content))

    def test_a_list_with_only_unknown_ids_is_still_rewritten(self) -> None:
        rewrite = rewrite_copy(
            _copy([{"lo_id": "gone", "activity_ids": []}]), MAP, valid_ids=VALID
        )

        assert rewrite.content is not None
        self.assertEqual(rewrite.content["missions"], [])
        self.assertEqual(rewrite.report["ids_changed"], 0)

    def test_without_valid_ids_unknown_entries_stay(self) -> None:
        content = _copy([{"lo_id": "gone", "activity_ids": []}])
        self.assertIsNone(rewrite_copy(content, MAP).content)
        rewrite = rewrite_copy(
            _copy(
                [
                    {"lo_id": "gone", "activity_ids": []},
                    {"lo_id": "a1", "activity_ids": []},
                ]
            ),
            MAP,
        )
        assert rewrite.content is not None
        self.assertEqual(_ids(rewrite.content), ["gone", "M"])
        self.assertEqual(rewrite.report["unknown_removed"], [])

    def test_unknown_pin_keys_are_removed(self) -> None:
        rewrite = rewrite_pins(
            {"enabled": True, PINS_KEY: {"gone": ["g"], "keep": ["k"]}},
            MAP,
            valid_ids=VALID,
        )

        assert rewrite.content is not None
        self.assertEqual(rewrite.content, {"enabled": True, PINS_KEY: {"keep": ["k"]}})
        self.assertEqual(rewrite.report["unknown_removed"], ["gone"])

    def test_the_plan_writes_a_space_whose_only_change_is_unknown_ids(self) -> None:
        plan = plan_space(
            _state(
                copy=_event(
                    "$c", "@teacher:x", _copy([{"lo_id": "gone", "activity_ids": []}])
                ),
                mode=_event("$m", "@teacher:x", {PINS_KEY: {"gone": ["g"]}}),
            ),
            MAP,
            valid_ids=VALID,
        )
        self.assertEqual(
            [event_type for event_type, _ in plan.writes],
            ["pangea.course_missions", "pangea.teacher_mode"],
        )

    def test_valid_ids_must_hold_every_merged_id(self) -> None:
        base = {"room_id": "!r:x", "can_do_map": {"a1": "M"}, "dry_run": True}
        req, error = parse_request({**base, "valid_ids": ["M", "keep"]})
        assert req is not None, error
        self.assertEqual(req.valid_ids, frozenset({"M", "keep"}))
        self.assertIsNone(parse_request(base)[0].valid_ids)  # type: ignore[union-attr]
        for bad in (["keep"], [], "M", ["M", 1]):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_request({**base, "valid_ids": bad})[0])


if __name__ == "__main__":
    unittest.main()
