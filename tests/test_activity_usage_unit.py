"""Pure counting of the activity-usage reads (activity-usage.instructions.md)."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest import mock

from synapse.api.errors import AuthError

from synapse_pangea_chat.activity_usage import activity_usage as module
from synapse_pangea_chat.activity_usage.activity_usage import (
    ActivityUsageResource,
    ActivityUsageStore,
    Card,
    Session,
    activity_totals,
    cards,
    course_list_activities,
    learner_card,
    listable,
)

ANA = "@ana:x"
BEN = "@ben:x"
BOT = "@bot:x"
DONE = "2026-12-01T10:00:00.000Z"


def seat(user, finished=True, saved=True, camel=False):
    if camel:
        return {
            "userId": user,
            "finishedAt": DONE if finished else None,
            "archivedAt": DONE if saved else None,
        }
    return {
        "user_id": user,
        "finished_at": DONE if finished else None,
        "archived_at": DONE if saved else None,
    }


def roles(*seats):
    return {"roles": {str(i): s for i, s in enumerate(seats)}}


def event(sender, content, ts=0):
    return {"sender": sender, "content": content, "origin_server_ts": ts}


VOCAB_A = {"lemma": "casa", "type": "vocab", "cat": "NOUN", "times_used": 3}
VOCAB_A_AGAIN = {"lemma": "casa", "type": "vocab", "cat": "noun", "times_used": 1}
VOCAB_B = {"lemma": "casa", "type": "vocab", "cat": "", "times_used": 1}
VOCAB_A_CAPITAL = {"lemma": "Casa", "type": "vocab", "cat": "NOUN", "times_used": 1}
MORPH = {"lemma": "Past", "type": "morph", "cat": "Tense", "times_used": 2}


def card_from_uses(uses: Any) -> Optional[Card]:
    """One learner's card, read as a map of one learner."""
    with mock.patch.object(module.logger, "error"):
        read = cards({ANA: uses})
    return read[ANA] if read is not None else None


class TestCard(unittest.TestCase):
    def test_xp_is_every_use_and_words_are_distinct_vocab(self) -> None:
        card = card_from_uses([VOCAB_A, VOCAB_A_AGAIN, VOCAB_A_CAPITAL, VOCAB_B, MORPH])
        assert card is not None
        # The app keys each use by its lower-cased word, type and category,
        # and a later use with the same key replaces the earlier: casa/noun
        # keeps its last XP (1), plus casa/other (1) and the grammar (2).
        self.assertEqual(card.xp, 4)
        # casa/noun and casa/other.
        self.assertEqual(card.vocab_words, 2)

    def test_a_list_the_app_cannot_read_is_no_card(self) -> None:
        self.assertIsNone(card_from_uses("nope"))
        self.assertIsNone(card_from_uses([{"times_used": "3"}]))
        self.assertIsNone(card_from_uses([3]))
        # The app fails the whole card on an unknown type or a missing lemma.
        self.assertIsNone(card_from_uses([VOCAB_A, {"lemma": "x", "type": "?"}]))
        self.assertIsNone(card_from_uses([{"type": "vocab"}]))

    def test_a_null_xp_is_zero(self) -> None:
        card = card_from_uses([{"lemma": "ir", "type": "vocab", "times_used": None}])
        assert card is not None
        self.assertEqual((card.xp, card.vocab_words), (0, 1))

    def test_a_category_the_app_cannot_read_is_no_card(self) -> None:
        for categories in ([], [3]):
            entry = {"lemma": "ir", "type": "vocab", "categories": categories}
            self.assertIsNone(card_from_uses([entry]), categories)
        # A null first item is no category, not an error.
        entry = {"lemma": "ir", "type": "vocab", "categories": [None]}
        self.assertIsNotNone(card_from_uses([entry]))

    def test_a_null_category_falls_back_to_categories(self) -> None:
        entry = {"lemma": "ir", "type": "vocab", "cat": None, "categories": ["VERB"]}
        same = {"lemma": "ir", "type": "vocab", "cat": "verb"}
        card = card_from_uses([entry, same])
        assert card is not None
        self.assertEqual(card.vocab_words, 1)


def card_xp(summaries, user) -> int:
    card = learner_card(summaries, user)
    assert card is not None
    return card.xp


class TestLearnerCard(unittest.TestCase):
    def setUp(self) -> None:
        module._REPORTED_UNREADABLE.clear()

    def test_the_learners_own_slot_wins_over_the_rooms(self) -> None:
        summaries = {
            "analytics:" + ANA: event(ANA, {ANA: [MORPH]}),
            "analytics": event(ANA, {ANA: [VOCAB_A], BEN: [VOCAB_B]}),
        }
        self.assertEqual(card_xp(summaries, ANA), 2)
        self.assertEqual(card_xp(summaries, BEN), 1)

    def test_one_unreadable_learner_fails_the_whole_shared_slot(self) -> None:
        # The app reads the shared slot as one map: one bad use and nobody
        # gets a card from it, so the older summary is read instead.
        summaries = {
            "analytics": event(ANA, {ANA: [VOCAB_A], BEN: [{"type": "?"}]}),
            "es": event(BOT, {"analytics": {ANA: [MORPH]}}, ts=1),
        }
        # Nobody gets a card from it, and it is reported, without ids.
        with self.assertLogs(module.logger, "ERROR") as logged:
            self.assertEqual(card_xp(summaries, ANA), 2)
            self.assertIsNone(learner_card(summaries, BEN))
        self.assertNotIn("@", "".join(logged.output))

    def test_an_unreadable_own_slot_falls_back_to_the_room(self) -> None:
        summaries = {
            "analytics:" + ANA: event(ANA, {ANA: "not a list"}),
            "analytics": event(ANA, {ANA: [MORPH]}),
        }
        with self.assertLogs(module.logger, "ERROR"):
            self.assertEqual(card_xp(summaries, ANA), 2)

    def test_a_room_with_an_unreadable_summary_is_reported_once(self) -> None:
        summaries = {"analytics": event(ANA, {ANA: "not a list"})}
        with self.assertLogs(module.logger, "ERROR") as logged:
            learner_card(summaries, ANA, "!one:x")
            learner_card(summaries, BEN, "!one:x")
            learner_card(summaries, ANA, "!two:x")
        self.assertEqual(len(logged.output), 2)
        self.assertNotIn("!one", "".join(logged.output))
        with mock.patch.object(module.logger, "error") as error:
            learner_card(summaries, ANA, "!one:x")
        error.assert_not_called()

    def test_a_slot_written_by_someone_else_is_ignored(self) -> None:
        summaries = {"analytics:" + ANA: event(BEN, {ANA: [MORPH]})}
        self.assertIsNone(learner_card(summaries, ANA))

    def test_an_older_room_reads_its_newest_summary_naming_the_learner(
        self,
    ) -> None:
        summaries = {
            "es": event(BOT, {"analytics": {ANA: [VOCAB_A]}}, ts=1),
            "en": event(BOT, {"analytics": {ANA: [MORPH]}}, ts=2),
            "canonical": event(BOT, {"summary": "text"}, ts=3),
        }
        self.assertEqual(card_xp(summaries, ANA), 2)
        self.assertIsNone(learner_card(summaries, BEN))


class TestTotals(unittest.TestCase):
    def test_counts_per_learner_per_session_and_never_the_bot(self) -> None:
        sessions = [
            Session(
                plan={"activity_id": "a", "source_course_id": "c1"},
                roles=roles(seat(ANA), seat(BEN, saved=False), seat(BOT)),
                roles_ts=5,
                summaries={"analytics": event(ANA, {ANA: [VOCAB_A]})},
                joined=frozenset({ANA, BEN, BOT}),
            ),
            Session(
                plan={"activity_id": "a", "source_course_id": "c1"},
                # Two seats for one learner count once, as completed.
                roles=roles(seat(ANA, finished=False), seat(ANA, camel=True)),
                roles_ts=9,
                joined=frozenset({ANA}),
            ),
            # Only the bot: not started, and not when it was last played.
            Session(
                plan={"activity_id": "a"},
                roles=roles(seat(BOT)),
                roles_ts=11,
                joined=frozenset({BOT}),
            ),
            # A seat placed ahead of a join that failed is nobody's play.
            Session(
                plan={"activity_id": "a"},
                roles=roles(seat(BEN, finished=False, saved=False)),
                roles_ts=13,
            ),
            # No seats, no course: still a session room.
            Session(plan={"activity_id": "a"}),
        ]
        self.assertEqual(
            activity_totals("a", sessions),
            {
                "activity_id": "a",
                "session_rooms": 5,
                "sessions_started": 2,
                "learners_finished": 3,
                "completions": 2,
                "distinct_learners": 1,
                "courses": 1,
                "last_played_ms": 9,
                "completions_with_summary": 1,
                "summary_xp_sum": 3,
                "vocab_words_sum": 1,
            },
        )

    def test_a_reopened_seat_is_not_a_completion(self) -> None:
        # "Wait, I'm not done" clears the finished time; the saved time may
        # stay (roleplay) and is not enough alone.
        reopened = Session(
            plan={"activity_id": "a"},
            roles=roles({"user_id": ANA, "finished_at": None, "archived_at": DONE}),
            roles_ts=1,
            joined=frozenset({ANA}),
        )
        totals = activity_totals("a", [reopened])
        self.assertEqual(totals["completions"], 0)
        self.assertEqual(totals["learners_finished"], 0)
        self.assertEqual(totals["sessions_started"], 1)

    def test_an_activity_no_session_names_has_zeros(self) -> None:
        totals = activity_totals("gone", [])
        self.assertEqual(totals["session_rooms"], 0)
        self.assertIsNone(totals["last_played_ms"])


class TestListable(unittest.TestCase):
    def test_only_ids_shaped_like_cms_ids_are_returned(self) -> None:
        ids = ["0f8e-4a1b", "legacy_slug.v2", None, "", "@ana:x", "!room:x", "hi there"]
        with self.assertLogs(module.logger, "ERROR") as logged:
            self.assertEqual(listable(ids), ["0f8e-4a1b", "legacy_slug.v2"])
        # The count is logged, never the ids.
        self.assertNotIn("@ana", "".join(logged.output))


# --------------------------------------------------------------------------
# The store and the resource, over fakes
# --------------------------------------------------------------------------


class FakeDb:
    """Answers each query by its description, recording the arguments."""

    engine = SimpleNamespace(supports_using_any_list=True)

    def __init__(self, answers: Dict[str, Any]) -> None:
        self.answers = answers
        self.calls: List[tuple] = []

    async def execute(self, desc: str, sql: str, *args: Any) -> Any:
        self.calls.append((desc, args))
        answer = self.answers[desc]
        return answer(*args) if callable(answer) else answer


def fake_store(db: FakeDb, written_up_to: int = 1000) -> ActivityUsageStore:
    store = ActivityUsageStore.__new__(ActivityUsageStore)
    store._db = db  # type: ignore[assignment]
    store._main = SimpleNamespace(  # type: ignore[assignment]
        get_room_max_stream_ordering=lambda: written_up_to
    )
    return store


class TestStoreChanges(unittest.TestCase):
    def test_one_stream_position_larger_than_a_page_is_read_whole(self) -> None:
        # Three plan changes share position 7, more than a page of two: the
        # page reads position 7 whole and the plans each change replaced.
        crowded = [
            (7, "!a", "pangea.activity_plan", "$old-a"),
            (7, "!b", "pangea.activity_plan", "$old-b"),
            (7, "!c", "pangea.activity_roles", None),
        ]
        db = FakeDb(
            {
                "activity_usage_changes": crowded,
                "activity_usage_changes_at": crowded,
                "activity_usage_replaced_plans": [("old-1",), ("@not:an-id",)],
            }
        )
        page, replaced = asyncio.run(fake_store(db).changes(5, 100, 2))
        self.assertEqual(page.room_ids, ["!a", "!b", "!c"])
        self.assertEqual(page.cursor, 7)
        self.assertFalse(page.caught_up)
        self.assertEqual(replaced, ["old-1"])
        replaced_args = dict(db.calls)["activity_usage_replaced_plans"]
        self.assertEqual(set(replaced_args[0]), {"$old-a", "$old-b"})

    def test_a_truncated_page_ignores_the_row_past_it(self) -> None:
        # Position 9 is past the page (limit 1 reads two rows); its replaced
        # plan belongs to the next page.
        rows = [
            (8, "!a", "pangea.activity_roles", None),
            (9, "!b", "pangea.activity_plan", "$old-b"),
        ]
        db = FakeDb({"activity_usage_changes": rows})
        page, replaced = asyncio.run(fake_store(db).changes(5, 100, 1))
        self.assertEqual((page.room_ids, page.cursor), (["!a"], 8))
        self.assertEqual(replaced, [])
        self.assertNotIn("activity_usage_replaced_plans", dict(db.calls))


def request(**args: str) -> Any:
    return SimpleNamespace(args={k.encode(): [v.encode()] for k, v in args.items()})


def resource(
    store: Any, mode: str, admin: bool = True, auth_error: Optional[Exception] = None
) -> ActivityUsageResource:
    async def get_user_by_req(_request: Any) -> Any:
        if auth_error is not None:
            raise auth_error
        return SimpleNamespace(user=SimpleNamespace(to_string=lambda: "@admin:x"))

    async def is_user_admin(_user: str) -> bool:
        return admin

    made = ActivityUsageResource.__new__(ActivityUsageResource)
    made._api = SimpleNamespace(  # type: ignore[assignment]
        server_name="here.test", is_user_admin=is_user_admin
    )
    made._auth = SimpleNamespace(  # type: ignore[assignment]
        get_user_by_req=get_user_by_req
    )
    made._store = store
    made._mode = mode
    return made


def answer(made: ActivityUsageResource, req: Any) -> tuple:
    with mock.patch.object(module, "respond_with_json") as respond:
        asyncio.run(made._handle(req))
    respond.assert_called_once()
    _, code, body = respond.call_args.args
    return code, body


class TestResource(unittest.TestCase):
    def test_a_failed_live_read_answers_500_and_no_count(self) -> None:
        class Failing:
            async def in_use(self, _activity: str) -> int:
                raise RuntimeError("database gone")

        with self.assertLogs(module.logger, "ERROR"):
            code, body = answer(resource(Failing(), "in_use"), request(activity_id="a"))
        self.assertEqual(code, 500)
        self.assertNotIn("session_rooms", body)
        self.assertNotIn("course_lists", body)

    def test_in_use_answers_both_counts(self) -> None:
        class Counting:
            async def in_use(self, _activity: str) -> tuple:
                return 2, 3

        code, body = answer(resource(Counting(), "in_use"), request(activity_id="a"))
        self.assertEqual(code, 200)
        self.assertEqual(
            body, {"activity_id": "a", "session_rooms": 2, "course_lists": 3}
        )

    def test_a_cursor_whose_changes_were_lost_starts_over(self) -> None:
        class Lost:
            def written_up_to(self) -> int:
                return 500

            async def state_lost_before(self, cursor: int) -> bool:
                return cursor == 40

        code, body = answer(resource(Lost(), "changes"), request(since="here.test/40"))
        self.assertEqual(code, 200)
        self.assertEqual(body, {"resync": True, "cursor": "here.test/500"})

    def test_synapse_auth_answers_keep_their_own_code(self) -> None:
        locked = AuthError(401, "User account has been locked", "M_USER_LOCKED")
        code, body = answer(resource(None, "in_use", auth_error=locked), request())
        self.assertEqual((code, body["errcode"]), (401, "M_USER_LOCKED"))
        code, body = answer(resource(None, "in_use", admin=False), request())
        self.assertEqual((code, body["errcode"]), (403, "M_FORBIDDEN"))


class TestFullReadPages(unittest.TestCase):
    class Store:
        def __init__(self) -> None:
            self.after: List[str] = []

        async def activity_ids(self, after: str, limit: int) -> List[str]:
            self.after.append(after)
            return ["good-1", "@ana:example.org"][:limit]

        async def totals(self, ids: List[str]) -> List[Dict[str, Any]]:
            return [{"activity_id": a} for a in ids]

    def test_the_page_token_never_shows_an_id_the_filter_left_out(self) -> None:
        store = self.Store()
        with self.assertLogs(module.logger, "ERROR"):
            code, body = answer(resource(store, "activities"), request(limit="2"))
        self.assertEqual(code, 200)
        self.assertEqual(body["activities"], [{"activity_id": "good-1"}])
        self.assertNotIn("@", body["next_after"])
        self.assertNotIn("ana", body["next_after"])
        # Sent back, it pages on from the id it stands for.
        with self.assertLogs(module.logger, "ERROR"):
            answer(
                resource(store, "activities"),
                request(limit="2", after=body["next_after"]),
            )
        self.assertEqual(store.after, ["", "@ana:example.org"])

    def test_a_token_this_endpoint_did_not_return_is_refused(self) -> None:
        for token in ("not base64!", "YW!Jj", "abc-123", "YWJjZA"):
            code, _ = answer(resource(self.Store(), "activities"), request(after=token))
            self.assertEqual(code, 400, token)


class FakeTxn:
    """Answers the catch-up's reads by a fragment of their SQL and records
    every statement."""

    def __init__(
        self,
        position: Optional[int],
        oldest_change: int = 1,
        plan_changes: Optional[List[tuple]] = None,
        left_state: Optional[List[tuple]] = None,
        last_issued: int = 10**9,
        list_changes: Optional[List[tuple]] = None,
        lists: Optional[List[tuple]] = None,
        left_lists: Optional[List[tuple]] = None,
    ) -> None:
        self.position = position
        self.last_issued = last_issued
        self.oldest_change = oldest_change
        # (room, stream, plan dropped) and the left rooms' last state rows.
        self.plan_changes = (
            plan_changes if plan_changes is not None else [("!a", 20, False)]
        )
        self.left_state = left_state or []
        # Course lists: (room, stream, dropped) changes; each space's current
        # list as (room, event json); and the left spaces' drops as
        # (room, stream, type, replaced event json).
        self.list_changes = list_changes or []
        self.lists = lists or []
        self.left_lists = left_lists or []
        self.sql: List[str] = []
        self.args: List[Any] = []
        self._last = ""

    def execute(self, sql: str, args: Any = ()) -> None:
        self.sql.append(sql)
        self.args.append(args)
        self._last = sql

    def execute_values(self, sql: str, values: Any, fetch: bool = True) -> None:
        self.sql.append(sql)
        self.args.append(list(values))
        self._last = sql

    def fetchone(self) -> Any:
        if "FROM pangea_activity_session_room_position" in self._last:
            return None if self.position is None else (self.position,)
        if "events_stream_seq" in self._last:
            return (self.last_issued,)
        if "MIN(stream_id)" in self._last:
            return (self.oldest_change,)
        if "FROM events" in self._last:
            return (1,)
        raise AssertionError(self._last)

    def fetchall(self) -> Any:
        lists = module.COURSE_LIST_TYPE in tuple(self.args[-1])
        if "LEFT JOIN event_json ej ON ej.event_id = d.prev_event_id" in self._last:
            return self.left_lists
        if lists and "FROM current_state_delta_stream" in self._last:
            return self.list_changes
        if lists and "FROM current_state_events cse" in self._last:
            # ``= ANY(?)``: the rooms come as one list argument.
            rooms = {r for arg in self.args[-1][1:] for r in arg}
            return [r for r in self.lists if not rooms or r[0] in rooms]
        if "INNER JOIN event_json ej ON ej.event_id = d.prev_event_id" in self._last:
            return self.left_state
        if "FROM current_state_delta_stream" in self._last:
            return self.plan_changes
        if "FROM room_memberships" in self._last:
            return [("!gone", ANA)]
        raise AssertionError(self._last)

    def wrote(self) -> List[str]:
        return [q.split()[0] for q in self.sql if q.split()[0] in ("DELETE", "INSERT")]

    def listed(self) -> set:
        return {
            row
            for q, rows in zip(self.sql, self.args)
            if "INSERT INTO pangea_activity_course_list" in q
            for row in rows
        }

    def kept(self) -> List[Any]:
        return [
            row
            for q, rows in zip(self.sql, self.args)
            if "INSERT INTO pangea_activity_session_room_kept" in q
            for row in rows
        ]


def catch_up(txn: FakeTxn, upto: int) -> None:
    store = fake_store(FakeDb({}))
    store._catch_up_txn(txn, upto)


class TestCatchUp(unittest.TestCase):
    def test_a_position_at_or_past_this_readers_is_left_alone(self) -> None:
        for position in (100, 150):
            txn = FakeTxn(position)
            catch_up(txn, 100)
            self.assertEqual(txn.wrote(), [], position)

    def test_a_position_past_every_event_written_rebuilds(self) -> None:
        # Only a broken restore puts it there; a record missing rooms would
        # let the delete check pass, so it is rebuilt and reported.
        txn = FakeTxn(500, last_issued=400)
        with self.assertLogs(module.logger, "ERROR"):
            catch_up(txn, 100)
        self.assertIn("DELETE FROM pangea_activity_session_room", txn.sql)

    def test_no_position_builds_the_record_whole(self) -> None:
        txn = FakeTxn(None)
        catch_up(txn, 100)
        # Sessions, then course lists, then purged copies of each, then the
        # position.
        self.assertEqual(
            txn.wrote(),
            ["DELETE", "INSERT", "DELETE", "DELETE", "DELETE", "DELETE", "DELETE"]
            + ["INSERT"],
        )
        self.assertIn("DELETE FROM pangea_activity_session_room", txn.sql)

    def test_a_position_the_change_record_no_longer_reaches_rebuilds(self) -> None:
        txn = FakeTxn(10, oldest_change=50)
        with self.assertLogs(module.logger, "WARNING"):
            catch_up(txn, 100)
        self.assertIn("DELETE FROM pangea_activity_session_room", txn.sql)

    def test_a_position_behind_follows_only_the_rooms_that_changed(self) -> None:
        txn = FakeTxn(10)
        catch_up(txn, 100)
        self.assertNotIn("DELETE FROM pangea_activity_session_room", txn.sql)
        self.assertTrue(any("current_state_delta_stream" in q for q in txn.sql))
        self.assertEqual(
            txn.wrote(),
            ["DELETE", "INSERT", "DELETE", "DELETE", "DELETE", "DELETE", "INSERT"],
        )
        self.assertEqual(txn.kept(), [])
        # A purged room's copy is deleted on every catch-up.
        self.assertTrue(any("NOT EXISTS (SELECT 1 FROM rooms" in q for q in txn.sql))

    def test_a_room_the_server_left_is_kept_from_its_last_state(self) -> None:
        def row(kind: str, key: str, content: Any, stream: int = 30) -> tuple:
            return (
                "!gone",
                stream,
                kind,
                key,
                json.dumps({"sender": ANA, "content": content, "origin_server_ts": 5}),
            )

        txn = FakeTxn(
            10,
            plan_changes=[("!gone", 20, False), ("!gone", 30, True)],
            left_state=[
                row("m.room.create", "", {}),
                row("pangea.activity_plan", "", {"activity_id": "act-1"}),
                row("pangea.activity_roles", "", roles(seat(ANA))),
                row("pangea.activity_summary", "analytics", {ANA: [MORPH]}),
                # A drop earlier than the room's latest one is not its last state.
                row("pangea.activity_plan", "", {"activity_id": "old"}, stream=12),
            ],
        )
        catch_up(txn, 100)
        [(room, activity, raw)] = txn.kept()
        self.assertEqual((room, activity), ("!gone", "act-1"))
        copy = module._session_from_json(room, raw)
        assert copy is not None
        totals = activity_totals("act-1", [copy])
        self.assertEqual((totals["completions"], totals["summary_xp_sum"]), (1, 2))

    def test_a_plan_dropped_by_a_state_reset_is_not_kept(self) -> None:
        # The server is still in the room: its create event was not dropped.
        txn = FakeTxn(
            10,
            plan_changes=[("!reset", 30, True)],
            left_state=[
                (
                    "!reset",
                    30,
                    "pangea.activity_plan",
                    "",
                    json.dumps({"content": {"activity_id": "act-1"}}),
                )
            ],
        )
        with self.assertLogs(module.logger, "WARNING") as logged:
            catch_up(txn, 100)
        self.assertEqual(txn.kept(), [])
        self.assertNotIn("!reset", "".join(logged.output))

    def test_left_rooms_past_one_batch_are_all_kept(self) -> None:
        def left(room: str) -> List[tuple]:
            return [
                (room, 30, "m.room.create", "", "{}"),
                (
                    room,
                    30,
                    "pangea.activity_plan",
                    "",
                    json.dumps({"content": {"activity_id": "act-" + room[1:]}}),
                ),
            ]

        txn = FakeTxn(
            10,
            plan_changes=[("!a", 30, True), ("!b", 30, True)],
            left_state=left("!a") + left("!b"),
        )
        with mock.patch.object(module, "_KEEP_BATCH", 1):
            catch_up(txn, 100)
        self.assertEqual({r[0] for r in txn.kept()}, {"!a", "!b"})

    def test_a_room_whose_plan_came_back_is_not_kept(self) -> None:
        txn = FakeTxn(10, plan_changes=[("!r", 20, True), ("!r", 25, False)])
        catch_up(txn, 100)
        self.assertEqual(txn.kept(), [])


def course_list(*missions: Any, removed: Any = None) -> str:
    content: Dict[str, Any] = {"version": 1, "revision": 1, "missions": list(missions)}
    if removed is not None:
        content["removed_missions"] = removed
    return json.dumps({"content": content})


class TestCourseListActivities(unittest.TestCase):
    def test_shown_hidden_and_removed_can_dos_all_count(self) -> None:
        content = json.loads(
            course_list(
                {"lo_id": "lo1", "activity_ids": ["a", "b"]},
                {"lo_id": "lo2", "activity_ids": [], "removed_activity_ids": ["c"]},
                removed=[{"lo_id": "lo3", "activity_ids": ["d"], "shown_count": 1}],
            )
        )["content"]
        self.assertEqual(course_list_activities(content), {"a", "b", "c", "d"})

    def test_a_list_the_app_would_refuse_still_counts_its_ids(self) -> None:
        # The delete check refuses when in doubt: a bad version, a duplicate
        # Can-Do or a non-text id elsewhere does not hide the ids that are
        # there.
        content = {
            "version": 7,
            "missions": [
                {"lo_id": "lo1", "activity_ids": ["a", 3, None, ""]},
                {"lo_id": "lo1", "activity_ids": "b"},
                "junk",
            ],
            "removed_missions": [{"activity_ids": ["c"]}],
        }
        self.assertEqual(course_list_activities(content), {"a", "c"})

    def test_anything_but_a_list_names_nothing(self) -> None:
        contents: List[Any] = [None, [], "x", {}, {"missions": {"a": 1}}]
        for content in contents:
            self.assertEqual(course_list_activities(content), set(), content)

    def test_only_the_fields_of_the_shape_count(self) -> None:
        # A removed Can-Do has no hidden list; a note is text, not ids.
        content = {
            "missions": [{"lo_id": "lo1", "activity_ids": [], "note": "a"}],
            "removed_missions": [{"activity_ids": [], "removed_activity_ids": ["x"]}],
        }
        self.assertEqual(course_list_activities(content), set())


class TestCourseListCatchUp(unittest.TestCase):
    LIST = course_list({"lo_id": "lo1", "activity_ids": ["a"]})

    def test_a_whole_build_reads_every_list_the_server_holds(self) -> None:
        txn = FakeTxn(None, lists=[("!c1", self.LIST), ("!c2", "{}")])
        catch_up(txn, 100)
        self.assertEqual(txn.listed(), {("!c1", "a")})
        # Only spaces the server is in are cleared: a left space keeps its
        # rows past the reach of the change record.
        [clear] = [
            q
            for q in txn.sql
            if "DELETE FROM pangea_activity_course_list c" in q
            and "EXISTS (SELECT 1 FROM current_state_events" in q
        ]
        self.assertIn("cse.type = ?", clear)

    def test_a_changed_list_is_read_again_and_others_left_alone(self) -> None:
        txn = FakeTxn(
            10,
            list_changes=[("!c1", 20, False)],
            lists=[("!c1", self.LIST), ("!c2", self.LIST)],
        )
        catch_up(txn, 100)
        self.assertEqual(txn.listed(), {("!c1", "a")})
        cleared = [
            a
            for q, a in zip(txn.sql, txn.args)
            if q.startswith("DELETE FROM pangea_activity_course_list WHERE")
        ]
        self.assertEqual(cleared, [[["!c1"]]])

    def test_no_changed_list_writes_nothing_but_the_purge_cleanup(self) -> None:
        txn = FakeTxn(10, list_changes=[])
        catch_up(txn, 100)
        self.assertEqual(txn.listed(), set())
        self.assertFalse(
            any(
                q.startswith("DELETE FROM pangea_activity_course_list WHERE")
                for q in txn.sql
            )
        )
        self.assertTrue(
            any(
                "pangea_activity_course_list c WHERE NOT EXISTS (SELECT 1 FROM rooms"
                in q
                for q in txn.sql
            )
        )

    def test_a_space_the_server_left_keeps_its_last_list(self) -> None:
        txn = FakeTxn(
            10,
            list_changes=[("!gone", 20, False), ("!gone", 30, True)],
            left_lists=[
                ("!gone", 30, "m.room.create", "{}"),
                ("!gone", 30, "pangea.course_missions", self.LIST),
                # An earlier drop is not the space's last list.
                (
                    "!gone",
                    12,
                    "pangea.course_missions",
                    course_list({"lo_id": "lo9", "activity_ids": ["old"]}),
                ),
            ],
        )
        catch_up(txn, 100)
        self.assertEqual(txn.listed(), {("!gone", "a")})

    def test_a_list_dropped_by_a_state_reset_names_nothing(self) -> None:
        txn = FakeTxn(
            10,
            list_changes=[("!reset", 30, True)],
            left_lists=[("!reset", 30, "pangea.course_missions", self.LIST)],
        )
        with self.assertLogs(module.logger, "WARNING") as logged:
            catch_up(txn, 100)
        self.assertEqual(txn.listed(), set())
        self.assertNotIn("!reset", "".join(logged.output))

    def test_changed_spaces_past_one_batch_are_all_read(self) -> None:
        txn = FakeTxn(
            10,
            list_changes=[("!a", 20, False), ("!b", 21, False)],
            lists=[("!a", self.LIST), ("!b", self.LIST)],
        )
        with mock.patch.object(module, "_KEEP_BATCH", 1):
            catch_up(txn, 100)
        self.assertEqual(txn.listed(), {("!a", "a"), ("!b", "a")})


class TestRegistration(unittest.TestCase):
    def test_sqlite_registers_no_reads_and_says_why(self) -> None:
        registered: List[str] = []
        db = SimpleNamespace(engine=SimpleNamespace(supports_using_any_list=False))
        api = SimpleNamespace(
            _hs=SimpleNamespace(
                get_datastores=lambda: SimpleNamespace(main=SimpleNamespace(db_pool=db))
            ),
            register_web_resource=lambda path, resource: registered.append(path),
        )
        with self.assertLogs(module.logger, "ERROR") as logged:
            self.assertIsNone(module.register_activity_usage(api))  # type: ignore[arg-type]
        self.assertEqual(registered, [])
        self.assertIn("PostgreSQL", "".join(logged.output))


class TestEnsure(unittest.TestCase):
    def run_create(self, kept_exists: bool, lists_exist: bool = True) -> FakeTxn:
        txn = FakeTxn(None)

        def exists() -> tuple:
            if "pangea_activity_course_list" in txn._last:
                return ("t",) if lists_exist else (None,)
            return ("t",) if kept_exists else (None,)

        txn.fetchone = exists  # type: ignore[method-assign]

        class Db:
            async def runInteraction(self, _desc: str, func: Any) -> None:
                func(txn)

        store = ActivityUsageStore.__new__(ActivityUsageStore)
        store._db = Db()  # type: ignore[assignment]
        store._ready = False
        with mock.patch.object(module, "lock_schema"):
            asyncio.run(store._ensure())
        return txn

    def test_a_record_built_before_rooms_were_kept_is_built_again(self) -> None:
        drop = "DELETE FROM pangea_activity_session_room_position"
        self.assertIn(drop, self.run_create(kept_exists=False).sql)
        self.assertNotIn(drop, self.run_create(kept_exists=True).sql)

    def test_a_record_built_before_course_lists_were_read_is_built_again(
        self,
    ) -> None:
        drop = "DELETE FROM pangea_activity_session_room_position"
        self.assertIn(drop, self.run_create(kept_exists=True, lists_exist=False).sql)
