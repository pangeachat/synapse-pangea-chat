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
    made._config = SimpleNamespace(access_levels={})  # type: ignore[assignment]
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

    def test_in_use_refuses_an_id_no_list_could_record(self) -> None:
        class Never:
            async def in_use(self, _activity: str) -> tuple:
                raise AssertionError("not asked")

        for bad in ("a b", "x" * 129, "@user:server"):
            code, _ = answer(resource(Never(), "in_use"), request(activity_id=bad))
            self.assertEqual(code, 400, bad)

    def test_a_can_dos_failed_or_malformed_read_never_answers_a_count(self) -> None:
        class Failing:
            async def can_do_in_use(self, _can_do: str) -> int:
                raise RuntimeError("database gone")

        with self.assertLogs(module.logger, "ERROR"):
            code, body = answer(
                resource(Failing(), "can_do_in_use"), request(can_do_id="a")
            )
        self.assertEqual(code, 500)
        self.assertNotIn("course_lists", body)
        for bad in ("", "a b", "x" * 129):
            code, _ = answer(
                resource(Failing(), "can_do_in_use"), request(can_do_id=bad)
            )
            self.assertEqual(code, 400, bad)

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


# A list position that is caught up for every test's ``upto``.
CURRENT = 10**6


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
        list_position: Optional[int] = CURRENT,
        list_changes: Optional[List[tuple]] = None,
    ) -> None:
        self.position = position
        self.last_issued = last_issued
        self.oldest_change = oldest_change
        # (room, stream, plan dropped) and the left rooms' last state rows.
        self.plan_changes = (
            plan_changes if plan_changes is not None else [("!a", 20, False)]
        )
        self.left_state = left_state or []
        # Course lists (``pangea.course_missions`` only; pins never change
        # here): the position and each change as (room, stream, the event
        # holding the version it left, or None when that event is gone).
        self.list_position = list_position
        self.list_changes = list_changes or []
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
        if "FROM pangea_activity_course_list_position" in self._last:
            return None if self.list_position is None else (self.list_position,)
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
        kinds = set(module.LIST_TYPES) & {
            a for a in self.args[-1] if isinstance(a, str)
        }
        if kinds:
            if module.COURSE_LIST_TYPE not in kinds:
                return []
            if "FROM current_state_delta_stream" in self._last:
                return self.list_changes
        if "INNER JOIN event_json ej ON ej.event_id = d.prev_event_id" in self._last:
            return self.left_state
        if "FROM current_state_delta_stream" in self._last:
            return self.plan_changes
        if "FROM room_memberships" in self._last:
            return [("!gone", ANA)]
        raise AssertionError(self._last)

    def wrote(self) -> List[str]:
        return [q.split()[0] for q in self.sql if q.split()[0] in ("DELETE", "INSERT")]

    def list_inserts(self, kind: str = module.COURSE_LIST_TYPE) -> List[tuple]:
        """Each insert of list ids for ``kind``: (from current state or from
        replaced events, the rooms or event ids it reads; empty for all)."""
        out = []
        for q, args in zip(self.sql, self.args):
            if "INSERT INTO pangea_activity_course_list" not in q or args[0] != kind:
                continue
            source = "replaced" if "FROM event_json ej WHERE" in q else "current"
            # ``= ANY(?)``: the rooms or event ids come as one list argument.
            last = args[-1]
            out.append((source, set(last) if isinstance(last, list) else set()))
        return out

    def list_deletes(self) -> List[set]:
        return [
            set(args[1])
            for q, args in zip(self.sql, self.args)
            if q.startswith("DELETE FROM pangea_activity_course_list WHERE kind")
        ]

    def kept(self) -> List[Any]:
        return [
            row
            for q, rows in zip(self.sql, self.args)
            if "INSERT INTO pangea_activity_session_room_kept" in q
            for row in rows
        ]


def catch_up(txn: FakeTxn, upto: int) -> None:
    store = fake_store(FakeDb({}))
    store._catch_up_txn(txn, upto, module.ACTIVITY_LISTS)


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
        self.assertEqual(
            txn.wrote(), ["DELETE", "INSERT", "DELETE", "DELETE", "DELETE", "INSERT"]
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
            txn.wrote(), ["DELETE", "INSERT", "DELETE", "DELETE", "DELETE", "INSERT"]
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


class TestCourseListCatchUp(unittest.TestCase):
    def test_lists_follow_their_own_position(self) -> None:
        # Session rooms current, lists behind: only the lists catch up, and
        # only their position moves.
        txn = FakeTxn(150, list_position=10, list_changes=[("!c1", 20, "$v1")])
        catch_up(txn, 100)
        self.assertEqual(txn.list_inserts(), [("replaced", {"$v1"})])
        moved = [q for q in txn.sql if q.startswith("INSERT INTO pangea_activity")]
        self.assertTrue(all("course_list" in q for q in moved), moved)
        self.assertIn(
            "INSERT INTO pangea_activity_course_list_position", " ".join(moved)
        )

    def test_the_totals_reads_catch_up_no_list(self) -> None:
        # Only ``in_use`` needs the lists: a list no read can parse must not
        # hold back the totals.
        txn = FakeTxn(10, list_position=None)
        fake_store(FakeDb({}))._catch_up_txn(txn, 100, None)
        self.assertEqual(txn.list_inserts(), [])
        self.assertFalse(any("course_list_position" in q for q in txn.sql))

    def test_a_current_list_position_reads_no_list(self) -> None:
        txn = FakeTxn(10, list_position=100)
        catch_up(txn, 100)
        self.assertEqual(txn.list_inserts(), [])
        self.assertFalse(
            any(
                "pangea_activity_course_list" in q
                for q in txn.sql
                if q.startswith(("DELETE", "INSERT"))
            )
        )

    def test_no_list_position_reads_every_list_and_pins(self) -> None:
        txn = FakeTxn(100, list_position=None)
        catch_up(txn, 100)
        for kind in module.LIST_TYPES:
            self.assertEqual(txn.list_inserts(kind), [("current", set())], kind)
        # Only spaces holding the state now are cleared: one that lost it
        # keeps its rows.
        cleared = [q for q in txn.sql if "c.kind = ? AND EXISTS" in q]
        self.assertEqual(len(cleared), 2)
        # A whole build sweeps purged spaces' rows.
        self.assertTrue(any(_SWEEP in q for q in txn.sql))

    def test_a_whole_build_then_sets_recorded_changes_as_of_upto(self) -> None:
        # The list was dropped after ``upto``, so current state misses it;
        # its version as of ``upto`` is read from the record instead.
        txn = FakeTxn(100, list_position=None, list_changes=[("!c1", 90, "$v")])
        catch_up(txn, 100)
        # Then current state, for every other space only.
        self.assertEqual(
            txn.list_inserts(), [("replaced", {"$v"}), ("current", {"!c1"})]
        )
        current = [q for q in txn.sql if "AND NOT (cse.room_id" in q]
        self.assertEqual(len(current), 1)

    def test_a_list_position_out_of_reach_or_impossible_rebuilds(self) -> None:
        with self.assertLogs(module.logger, "WARNING"):
            txn = FakeTxn(100, list_position=10, oldest_change=50)
            catch_up(txn, 100)
        self.assertEqual(txn.list_inserts()[0], ("current", set()))
        with self.assertLogs(module.logger, "ERROR"):
            txn = FakeTxn(100, list_position=500, last_issued=400)
            catch_up(txn, 100)
        self.assertEqual(txn.list_inserts()[0], ("current", set()))

    def test_a_changed_list_is_read_from_its_version_and_others_left_alone(
        self,
    ) -> None:
        txn = FakeTxn(100, list_position=10, list_changes=[("!c1", 20, "$v1")])
        catch_up(txn, 100)
        self.assertEqual(txn.list_deletes(), [{"!c1"}])
        # Never from current state, which may be past ``upto``.
        self.assertEqual(txn.list_inserts(), [("replaced", {"$v1"})])
        # Purged spaces are swept only by a whole build: no full scan per edit.
        self.assertFalse(any(_SWEEP in q for q in txn.sql))

    def test_the_latest_change_in_range_wins(self) -> None:
        # Edited, then dropped (the server left, or a state reset): the
        # record gives the event the drop replaced, so its ids keep counting.
        txn = FakeTxn(
            100,
            list_position=10,
            list_changes=[("!gone", 20, "$edit"), ("!gone", 30, "$last")],
        )
        catch_up(txn, 100)
        self.assertEqual(txn.list_deletes(), [{"!gone"}])
        self.assertEqual(txn.list_inserts(), [("replaced", {"$last"})])

    def test_a_version_whose_event_is_gone_keeps_its_rows(self) -> None:
        txn = FakeTxn(100, list_position=10, list_changes=[("!gone", 30, None)])
        with self.assertLogs(module.logger, "ERROR") as logged:
            catch_up(txn, 100)
        self.assertEqual(txn.list_deletes(), [])
        self.assertEqual(txn.list_inserts(), [])
        self.assertNotIn("!gone", "".join(logged.output))

    def test_changed_spaces_past_one_batch_are_all_read(self) -> None:
        txn = FakeTxn(
            100,
            list_position=10,
            list_changes=[("!a", 20, "$a"), ("!b", 21, "$b")],
        )
        with mock.patch.object(module, "_KEEP_BATCH", 1):
            catch_up(txn, 100)
        self.assertEqual(
            txn.list_inserts(), [("replaced", {"$a"}), ("replaced", {"$b"})]
        )


_SWEEP = "pangea_activity_course_list c WHERE NOT EXISTS (SELECT 1 FROM rooms"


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
            self.assertIsNone(module.register_activity_usage(api, SimpleNamespace()))  # type: ignore[arg-type]
        self.assertEqual(registered, [])
        self.assertIn("PostgreSQL", "".join(logged.output))


class TestEnsure(unittest.TestCase):
    def run_create(self, kept_exists: bool) -> FakeTxn:
        txn = FakeTxn(None)
        txn.fetchone = lambda: ("t",) if kept_exists else (None,)  # type: ignore[method-assign]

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

    def test_course_lists_get_their_own_position(self) -> None:
        sql = self.run_create(kept_exists=True).sql
        self.assertIn(module._CREATE_COURSE_LIST_POSITION_SQL, sql)
        # The session rooms' record is not rebuilt for it.
        self.assertNotIn("DELETE FROM pangea_activity_session_room_position", sql)
