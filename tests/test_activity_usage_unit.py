"""Pure counting of the activity-usage reads (activity-usage.instructions.md)."""

import unittest

from synapse_pangea_chat.activity_usage.activity_usage import (
    Session,
    activity_totals,
    card_from_uses,
    learner_card,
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


class TestCard(unittest.TestCase):
    def test_xp_is_every_use_and_words_are_distinct_vocab(self) -> None:
        card = card_from_uses([VOCAB_A, VOCAB_A_AGAIN, VOCAB_A_CAPITAL, VOCAB_B, MORPH])
        assert card is not None
        self.assertEqual(card.xp, 8)
        # casa/noun (three times, case ignored as the app's key does) and
        # casa/other.
        self.assertEqual(card.vocab_words, 2)

    def test_a_list_the_app_cannot_read_is_no_card(self) -> None:
        self.assertIsNone(card_from_uses("nope"))
        self.assertIsNone(card_from_uses([{"times_used": "3"}]))
        self.assertIsNone(card_from_uses([3]))
        # The app fails the whole card on an unknown type or a missing lemma.
        self.assertIsNone(card_from_uses([VOCAB_A, {"lemma": "x", "type": "?"}]))
        self.assertIsNone(card_from_uses([{"type": "vocab"}]))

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
    def test_the_learners_own_slot_wins_over_the_rooms(self) -> None:
        summaries = {
            "analytics:" + ANA: event(ANA, {ANA: [MORPH]}),
            "analytics": event(ANA, {ANA: [VOCAB_A], BEN: [VOCAB_B]}),
        }
        self.assertEqual(card_xp(summaries, ANA), 2)
        self.assertEqual(card_xp(summaries, BEN), 1)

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
            ),
            Session(
                plan={"activity_id": "a", "source_course_id": "c1"},
                # Two seats for one learner count once, as completed.
                roles=roles(seat(ANA, finished=False), seat(ANA, camel=True)),
                roles_ts=9,
            ),
            # Only the bot: not started, and not when it was last played.
            Session(plan={"activity_id": "a"}, roles=roles(seat(BOT)), roles_ts=11),
            # No seats, no course: still a session room.
            Session(plan={"activity_id": "a"}),
        ]
        self.assertEqual(
            activity_totals("a", sessions),
            {
                "activity_id": "a",
                "session_rooms": 4,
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
        )
        totals = activity_totals("a", [reopened])
        self.assertEqual(totals["completions"], 0)
        self.assertEqual(totals["learners_finished"], 0)
        self.assertEqual(totals["sessions_started"], 1)

    def test_an_activity_no_session_names_has_zeros(self) -> None:
        totals = activity_totals("gone", [])
        self.assertEqual(totals["session_rooms"], 0)
        self.assertIsNone(totals["last_played_ms"])
