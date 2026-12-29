"""The activity-usage reads against a real Synapse and PostgreSQL.

Design: activity-usage.instructions.md. The server is shared by the class, so
every assertion is scoped to the activity ids its own test made.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import psycopg2
import requests

from tests.base_e2e import SERVER_NAME, BaseSynapseE2ETest

USAGE = "/_synapse/client/pangea/v1/activity_usage/"
PLAN = "pangea.activity_plan"
ROLES = "pangea.activity_roles"
SUMMARY = "pangea.activity_summary"
COURSE_LIST = "pangea.course_missions"
SYNAPSE_CONFIG = {
    "rc_joins": {"local": {"per_second": 9999, "burst_count": 9999}},
    "rc_message": {"per_second": 9999, "burst_count": 9999},
}
DONE = "2026-12-01T10:00:00.000Z"


def uses(*words: str, grammar: int = 0) -> List[Dict[str, Any]]:
    """A use list: each vocab word worth 2 XP, each grammar construct 1."""
    out: List[Dict[str, Any]] = [
        {"lemma": w, "type": "vocab", "cat": "NOUN", "times_used": 2} for w in words
    ]
    out += [
        {"lemma": f"g{i}", "type": "morph", "cat": "Tense", "times_used": 1}
        for i in range(grammar)
    ]
    return out


def seat(user: str, role: str, finished: bool, saved: bool) -> Dict[str, Any]:
    return {
        "id": role,
        "user_id": user,
        "role": role,
        "finished_at": DONE if finished else None,
        "archived_at": DONE if saved else None,
    }


class TestActivityUsageE2E(BaseSynapseE2ETest):
    async def setup_server(self) -> None:
        await self.homeserver(synapse_config_overrides=SYNAPSE_CONFIG)

    # -- requests --

    def call(
        self, path: str, token: Optional[str], params: Optional[Dict[str, str]] = None
    ) -> requests.Response:
        headers = {"Authorization": "Bearer " + token} if token else {}
        return requests.get(
            self.server_url + USAGE + path, params=params, headers=headers, timeout=30
        )

    def ok(self, response: requests.Response) -> Dict[str, Any]:
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        # No Matrix id, room id or alias ever leaves these reads.
        for sigil in ("@", "!", "#"):
            self.assertNotIn(sigil, response.text, body)
        return body

    def in_use(self, token: str, activity: str) -> int:
        return self.uses(token, activity)["session_rooms"]

    def course_lists(self, token: str, activity: str) -> int:
        return self.uses(token, activity)["course_lists"]

    def uses(self, token: str, activity: str) -> Dict[str, Any]:
        body = self.ok(self.call("in_use", token, {"activity_id": activity}))
        # Counts only, beside the id the caller sent.
        self.assertEqual(
            set(body), {"activity_id", "session_rooms", "course_lists"}, body
        )
        self.assertEqual(body["activity_id"], activity)
        return body

    def can_do_lists(self, token: str, can_do: str) -> int:
        body = self.ok(self.call("can_do_in_use", token, {"can_do_id": can_do}))
        self.assertEqual(set(body), {"can_do_id", "course_lists"}, body)
        self.assertEqual(body["can_do_id"], can_do)
        return body["course_lists"]

    def full_read(self, token: str) -> Dict[str, Dict[str, Any]]:
        found: Dict[str, Dict[str, Any]] = {}
        after: Optional[str] = None
        while True:
            params = {"limit": "50"}
            if after is not None:
                params["after"] = after
            page = self.ok(self.call("activities", token, params))
            for totals in page["activities"]:
                found[totals["activity_id"]] = totals
            after = page["next_after"]
            if after is None:
                return found

    def changes(self, token: str, since: Optional[str]) -> Dict[str, Any]:
        params = {"since": since} if since is not None else None
        return self.ok(self.call("changes", token, params))

    def follow(
        self, token: str, since: str, wanted: Dict[str, Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Follow changes until each wanted activity last reported the wanted
        figures; returns the cursor and every activity seen."""
        seen: Dict[str, Dict[str, Any]] = {}
        cursor = since
        for _ in range(50):
            page = self.changes(token, cursor)
            self.assertFalse(page["resync"], page)
            for totals in page["activities"]:
                seen[totals["activity_id"]] = totals
            cursor = page["cursor"]
            if all(
                a in seen and fields.items() <= seen[a].items()
                for a, fields in wanted.items()
            ):
                return {"cursor": cursor, "seen": seen}
        self.fail(f"Changes never reached {wanted}; saw {seen}")

    def module_errors(self) -> List[str]:
        """The ERROR lines this module logged during this test."""
        return [
            line
            for line in self.server_log()
            if "synapse_pangea_chat.activity_usage" in line and " - ERROR - " in line
        ]

    # -- rooms --

    def session(
        self,
        token: str,
        activity: str,
        course: Optional[str],
        mode: str = "Roleplay",
        invite: Optional[List[str]] = None,
    ) -> str:
        plan: Dict[str, Any] = {"activity_id": activity, "mode": mode}
        if course is not None:
            plan["source_course_id"] = course
        body: Dict[str, Any] = {
            "visibility": "private",
            "preset": "private_chat",
            "invite": invite or [],
            "initial_state": [{"type": PLAN, "state_key": "", "content": plan}],
            # Learners write their own summary slot, as in the app.
            "power_level_content_override": {"state_default": 0},
        }
        r = requests.post(
            self.server_url + "/_matrix/client/v3/createRoom",
            json=body,
            headers={"Authorization": "Bearer " + token},
            timeout=30,
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["room_id"]

    def put(self, token: str, room: str, kind: str, key: str, content: Any) -> None:
        path = f"/_matrix/client/v3/rooms/{quote(room, safe='')}/state/{kind}/" + quote(
            key, safe=""
        )
        r = requests.put(
            self.server_url + path,
            json=content,
            headers={"Authorization": "Bearer " + token},
            timeout=30,
        )
        self.assertEqual(r.status_code, 200, r.text)

    def join(self, token: str, room: str) -> None:
        r = requests.post(
            self.server_url + f"/_matrix/client/v3/join/{quote(room, safe='')}",
            json={},
            headers={"Authorization": "Bearer " + token},
            timeout=30,
        )
        self.assertEqual(r.status_code, 200, r.text)

    def leave(self, token: str, room: str) -> None:
        r = requests.post(
            self.server_url + f"/_matrix/client/v3/rooms/{quote(room, safe='')}/leave",
            json={},
            headers={"Authorization": "Bearer " + token},
            timeout=30,
        )
        self.assertEqual(r.status_code, 200, r.text)

    def purge(self, admin: str, room: str) -> None:
        headers = {"Authorization": "Bearer " + admin}
        r = requests.delete(
            self.server_url + f"/_synapse/admin/v2/rooms/{quote(room, safe='')}",
            json={"purge": True},
            headers=headers,
            timeout=30,
        )
        self.assertEqual(r.status_code, 200, r.text)
        status_url = (
            self.server_url
            + "/_synapse/admin/v2/rooms/delete_status/"
            + r.json()["delete_id"]
        )
        for _ in range(100):
            status = requests.get(status_url, headers=headers, timeout=30).json()
            if status.get("status") == "complete":
                return
            self.assertNotEqual(status.get("status"), "failed", status)
            time.sleep(0.1)
        self.fail(f"The purge never finished: {status}")

    def course_space(self, token: str, content: Dict[str, Any]) -> str:
        """A course space holding a Can-Do list, written by its creator."""
        r = requests.post(
            self.server_url + "/_matrix/client/v3/createRoom",
            json={
                "visibility": "private",
                "preset": "private_chat",
                "creation_content": {"type": "m.space"},
                "initial_state": [
                    {"type": COURSE_LIST, "state_key": "", "content": content}
                ],
            },
            headers={"Authorization": "Bearer " + token},
            timeout=30,
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["room_id"]

    def seats(self, token: str, room: str, *held: Dict[str, Any]) -> None:
        roles = {f"{s['id']}:{s['user_id']}": s for s in held}
        self.put(token, room, ROLES, "", {"roles": roles})

    # -- tests --

    async def test_only_a_server_admin_may_read(self) -> None:
        await self.setup_server()
        _, user = await self.new_user("user")
        for path in ("in_use", "can_do_in_use", "changes", "activities"):
            params = {"activity_id": "a", "can_do_id": "a"}
            self.assertEqual(self.call(path, None, params).status_code, 401, path)
            refused = self.call(path, user, params)
            self.assertEqual(refused.status_code, 403, (path, refused.text))

    async def test_in_use_counts_every_room_that_names_the_activity(self) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        learner_id, learner = await self.new_user("learner")
        activity = f"inuse-{self.tag}"
        self.assertEqual(self.in_use(admin, activity), 0)
        # One room with no seat yet and no course link; one with a seat.
        self.session(learner, activity, None)
        seated = self.session(learner, activity, "course-1")
        self.seats(learner, seated, seat(learner_id, "r1", False, False))
        self.session(learner, activity + "-other", None)
        self.assertEqual(self.in_use(admin, activity), 2)
        missing = self.call("in_use", admin)
        self.assertEqual(missing.status_code, 400, missing.text)

    async def test_totals_across_roleplay_and_discussion(self) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        ana_id, ana = await self.new_user("ana")
        ben_id, ben = await self.new_user("ben")
        bot_id, bot = await self._register_localpart(
            f"usage{self.tag}-bot", "pw", False
        )
        activity = f"totals-{self.tag}"
        cursor = self.changes(admin, None)["cursor"]

        # A roleplay in a course: Ana completes with her own slot and a room
        # slot that disagrees (her slot wins); the bot completes too and is
        # not a learner; Ben finishes but does not save.
        roleplay = self.session(ana, activity, "course-1", invite=[ben_id, bot_id])
        self.join(ben, roleplay)
        self.join(bot, roleplay)
        self.seats(
            ana,
            roleplay,
            seat(ana_id, "guide", True, True),
            seat(ben_id, "tourist", True, False),
            seat(bot_id, "waiter", True, True),
        )
        self.put(
            ana, roleplay, SUMMARY, "analytics:" + ana_id, {ana_id: uses("a", "b")}
        )
        self.put(ana, roleplay, SUMMARY, "analytics", {ana_id: uses("x")})

        # A discussion with no course link: Ana and Ben both complete; Ben
        # has only the room slot, Ana has no card at all.
        discussion = self.session(ana, activity, None, "Discussion", [ben_id])
        self.join(ben, discussion)
        self.seats(
            ana,
            discussion,
            seat(ana_id, "participant", True, True),
            seat(ben_id, "participant", True, True),
        )
        self.put(
            ana, discussion, SUMMARY, "analytics", {ben_id: uses("c", "c", grammar=3)}
        )
        # A slot written for Ana by someone else counts for nothing.
        self.put(ben, discussion, SUMMARY, "analytics:" + ana_id, {ana_id: uses("z")})

        # A room started by nobody still counts as in use, not as started.
        self.session(ana, activity, "course-2")

        expected = {
            "activity_id": activity,
            "session_rooms": 3,
            "sessions_started": 2,
            "learners_finished": 4,
            "completions": 3,
            "distinct_learners": 2,
            "courses": 2,
            "completions_with_summary": 2,
            # Ana's own slot (2 words, 4 XP) + Ben's room slot (1 word: his
            # two "c" uses share a key, so the app keeps the last one's 2 XP,
            # plus 3 XP of grammar).
            "summary_xp_sum": 4 + 5,
            "vocab_words_sum": 2 + 1,
        }
        totals = self.full_read(admin)[activity]
        self.assertIsInstance(totals.pop("last_played_ms"), int)
        self.assertEqual(totals, expected)
        followed = self.follow(admin, cursor, {activity: expected})
        self.assertEqual(self.in_use(admin, activity), 3)

        # "Wait, I'm not done": Ben reopens the discussion seat, and his
        # completion and card drop out on the next read.
        self.seats(
            ana,
            discussion,
            seat(ana_id, "participant", True, True),
            seat(ben_id, "participant", False, False),
        )
        self.follow(
            admin,
            followed["cursor"],
            {
                activity: {
                    "completions": 2,
                    "learners_finished": 3,
                    "distinct_learners": 1,
                    "completions_with_summary": 1,
                    "summary_xp_sum": 4,
                }
            },
        )

    async def test_older_rooms_seat_spellings_and_ids_that_are_not_cms_ids(
        self,
    ) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        ana_id, ana = await self.new_user("ana")
        ben_id, _ = await self.new_user("ben")
        activity = f"older-{self.tag}"
        room = self.session(ana, activity, None, invite=[ben_id])
        # Ana holds two seats, one in the app's older camelCase spelling;
        # she counts once, as completed. Ben was seated but never joined, so
        # his seat is nobody's play.
        seats = {
            "a": seat(ana_id, "guide", False, False),
            "b": {"userId": ana_id, "finishedAt": DONE, "archivedAt": DONE},
            "c": seat(ben_id, "tourist", True, True),
        }
        self.put(ana, room, ROLES, "", {"roles": seats})
        # A room summarized before the shared slot existed: one summary per
        # language, the map under ``analytics``.
        self.put(ana, room, SUMMARY, "es", {"analytics": {ana_id: uses("a")}})
        # A plan naming something that is not a CMS id is never listed.
        for odd in (ana_id, f"hi there {self.tag}"):
            self.session(ana, odd, None)

        found = self.full_read(admin)
        totals = found[activity]
        self.assertIsInstance(totals.pop("last_played_ms"), int)
        self.assertEqual(
            totals,
            {
                "activity_id": activity,
                "session_rooms": 1,
                "sessions_started": 1,
                "learners_finished": 1,
                "completions": 1,
                "distinct_learners": 1,
                "courses": 0,
                "completions_with_summary": 1,
                "summary_xp_sum": 2,
                "vocab_words_sum": 1,
            },
        )
        self.assertFalse([a for a in found if " " in a or ":" in a], found)

    async def test_the_session_room_record_rebuilds_when_it_cannot_follow(
        self,
    ) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        _, ana = await self.new_user("ana")
        activity = f"record-{self.tag}"
        self.session(ana, activity, None)
        self.assertEqual(self.in_use(admin, activity), 1)
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM pangea_activity_session_room WHERE activity_id = %s",
                (activity,),
            )
            # A position past every event Synapse has written (a broken
            # restore) is rebuilt: a missing room would pass a delete check.
            cur.execute(
                "UPDATE pangea_activity_session_room_position SET position = %s",
                (10**15,),
            )
        self.assertEqual(self.in_use(admin, activity), 1)
        # Once Synapse's state-change record no longer reaches back to the
        # position, the next read rebuilds the record whole.
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM pangea_activity_session_room WHERE activity_id = %s",
                (activity,),
            )
            cur.execute(
                "DELETE FROM current_state_delta_stream WHERE stream_id < "
                "(SELECT MAX(stream_id) FROM current_state_delta_stream)"
            )
            cur.execute("UPDATE pangea_activity_session_room_position SET position = 1")
        self.assertEqual(self.in_use(admin, activity), 1)
        # A plan removed from a room drops it from the record.
        room = self.session(ana, activity, None)
        self.assertEqual(self.in_use(admin, activity), 2)
        self.put(ana, room, PLAN, "", {})
        self.assertEqual(self.in_use(admin, activity), 1)

    async def test_a_room_everyone_left_keeps_its_totals_until_purged(
        self,
    ) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        ana_id, ana = await self.new_user("ana")
        activity = f"left-{self.tag}"
        room = self.session(ana, activity, None)
        self.seats(ana, room, seat(ana_id, "r", True, True))
        self.put(ana, room, SUMMARY, "analytics", {ana_id: uses("casa")})
        cursor = self.changes(admin, None)["cursor"]
        # Ana was the last local member: Synapse drops the room's state.
        self.leave(ana, room)
        self.assertEqual(self.in_use(admin, activity), 1)
        wanted = {"session_rooms": 1, "completions": 1, "summary_xp_sum": 2}
        self.follow(admin, cursor, {activity: wanted})
        self.assertLessEqual(wanted.items(), self.full_read(admin)[activity].items())
        # A record built from nothing finds the left room in the change record.
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM pangea_activity_session_room_kept")
            cur.execute("DELETE FROM pangea_activity_session_room_position")
        self.assertEqual(self.in_use(admin, activity), 1)
        self.assertLessEqual(wanted.items(), self.full_read(admin)[activity].items())
        # Purged, the room leaves every read.
        self.purge(admin, room)
        self.assertEqual(self.in_use(admin, activity), 0)
        self.assertNotIn(activity, self.full_read(admin))
        # Its copy is deleted, not only hidden, by the next catch-up that
        # follows any new event (a purge writes none).
        self.session(ana, f"after-{self.tag}", None)
        self.in_use(admin, activity)
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM pangea_activity_session_room_kept "
                "WHERE room_id = %s",
                (room,),
            )
            self.assertEqual(cur.fetchone()[0], 0)

    async def test_first_builds_at_once_all_answer(self) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        _, ana = await self.new_user("ana")
        activity = f"race-{self.tag}"
        for _ in range(3):
            self.session(ana, activity, None)
        self.course_space(
            ana, course_list({"lo_id": "lo1", "activity_ids": [activity]})
        )
        self.assertEqual(self.in_use(admin, activity), 3)  # makes the tables
        for _ in range(3):
            # A record never built: every reader starts the first build.
            with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
                cur.execute("DELETE FROM pangea_activity_session_room")
                cur.execute("DELETE FROM pangea_activity_session_room_position")
                cur.execute("DELETE FROM pangea_activity_course_list")
                cur.execute("DELETE FROM pangea_activity_course_list_position")
            with ThreadPoolExecutor(max_workers=6) as pool:
                answers = list(
                    pool.map(
                        lambda _: self.call("in_use", admin, {"activity_id": activity}),
                        range(6),
                    )
                )
            for r in answers:
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["session_rooms"], 3)
                self.assertEqual(r.json()["course_lists"], 1)

    async def test_a_plan_moved_to_another_activity_reports_both(self) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        ana_id, ana = await self.new_user("ana")
        old, new = f"old-{self.tag}", f"new-{self.tag}"
        room = self.session(ana, old, None)
        self.seats(ana, room, seat(ana_id, "r", True, True))
        cursor = self.changes(admin, None)["cursor"]
        self.put(ana, room, PLAN, "", {"activity_id": new})
        seen = self.follow(
            admin, cursor, {old: {"session_rooms": 0}, new: {"completions": 1}}
        )["seen"]
        self.assertEqual(seen[old]["completions"], 0)

    async def test_a_cursor_replays_and_one_that_does_not_fit_starts_over(
        self,
    ) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        ana_id, ana = await self.new_user("ana")
        activity = f"cursor-{self.tag}"
        start = self.changes(admin, None)
        self.assertTrue(start["resync"])
        self.assertNotIn("activities", start)
        room = self.session(ana, activity, None)
        self.seats(ana, room, seat(ana_id, "r", False, False))
        self.follow(admin, start["cursor"], {activity: {"sessions_started": 1}})
        # The same cursor returns the same activity again.
        again = self.changes(admin, start["cursor"])
        self.assertIn(activity, [a["activity_id"] for a in again["activities"]])

        # A page of one change at a time still reaches every activity, and
        # the full read pages one activity at a time.
        more = [f"{activity}-{i}" for i in range(3)]
        for other in more:
            self.seats(
                ana, self.session(ana, other, None), seat(ana_id, "r", False, False)
            )
        cursor = start["cursor"]
        paged: Dict[str, Any] = {}
        for _ in range(100):
            page = self.ok(self.call("changes", admin, {"since": cursor, "limit": "1"}))
            paged.update({a["activity_id"]: a for a in page["activities"]})
            cursor = page["cursor"]
            if page["caught_up"]:
                break
        self.assertTrue(set(more) <= set(paged), paged)
        after: Optional[str] = None
        listed: List[str] = []
        for _ in range(500):
            params = {"limit": "1"} if after is None else {"limit": "1", "after": after}
            page = self.ok(self.call("activities", admin, params))
            listed += [a["activity_id"] for a in page["activities"]]
            after = page["next_after"]
            if after is None:
                break
        self.assertEqual(sorted(listed), listed)
        self.assertTrue({activity, *more} <= set(listed))
        for limit in ("0", "x", "\u00b2", "1001"):
            r = self.call("activities", admin, {"limit": limit})
            self.assertEqual(r.status_code, 400, (limit, r.text))

        ahead = self.changes(admin, f"{SERVER_NAME}/{10**15}")
        self.assertTrue(ahead["resync"])
        bad = self.call("changes", admin, {"since": "x"})
        self.assertEqual(bad.status_code, 400, bad.text)
        moved = self.call("changes", admin, {"since": "elsewhere.org/5"})
        self.assertEqual(moved.status_code, 409, moved.text)

    # -- course Can-Do lists --

    async def test_a_course_list_counts_shown_hidden_and_removed_activities(
        self,
    ) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        _, teacher = await self.new_user("teacher")
        shown, hidden, gone = (f"{k}-{self.tag}" for k in ("shown", "hidden", "gone"))
        both = f"both-{self.tag}"
        for activity in (shown, hidden, gone, both):
            self.assertEqual(self.course_lists(admin, activity), 0)
        self.course_space(
            teacher,
            course_list(
                {"lo_id": "lo1", "activity_ids": [shown, both]},
                {"lo_id": "lo2", "activity_ids": [], "removed_activity_ids": [hidden]},
                removed=[
                    {"lo_id": "lo3", "activity_ids": [gone, both], "shown_count": 1}
                ],
            ),
        )
        for activity in (shown, hidden, gone):
            self.assertEqual(
                self.uses(admin, activity),
                {"activity_id": activity, "session_rooms": 0, "course_lists": 1},
            )
        # Named twice in one list, it is still one course list.
        self.assertEqual(self.course_lists(admin, both), 1)
        # A second course naming it counts too; a session is counted apart.
        self.course_space(
            teacher, course_list({"lo_id": "lo1", "activity_ids": [both]})
        )
        self.session(teacher, both, None)
        self.assertEqual(
            self.uses(admin, both),
            {"activity_id": both, "session_rooms": 1, "course_lists": 2},
        )

    async def test_a_list_edit_that_drops_the_activity_stops_counting_it(
        self,
    ) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        _, teacher = await self.new_user("teacher")
        activity, other = f"edit-{self.tag}", f"edit-other-{self.tag}"
        space = self.course_space(
            teacher, course_list({"lo_id": "lo1", "activity_ids": [activity, other]})
        )
        self.assertEqual(self.course_lists(admin, activity), 1)
        self.put(
            teacher,
            space,
            COURSE_LIST,
            "",
            course_list({"lo_id": "lo1", "activity_ids": [other]}, revision=2),
        )
        self.assertEqual(self.course_lists(admin, activity), 0)
        self.assertEqual(self.course_lists(admin, other), 1)
        # Hidden again, it counts again; an emptied list names nothing.
        self.put(
            teacher,
            space,
            COURSE_LIST,
            "",
            course_list(
                {
                    "lo_id": "lo1",
                    "activity_ids": [],
                    "removed_activity_ids": [activity],
                },
                revision=3,
            ),
        )
        self.assertEqual(self.course_lists(admin, activity), 1)
        self.assertEqual(self.course_lists(admin, other), 0)
        self.put(teacher, space, COURSE_LIST, "", {})
        self.assertEqual(self.course_lists(admin, activity), 0)

    async def test_a_space_everyone_left_keeps_its_list_until_purged(self) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        _, teacher = await self.new_user("teacher")
        activity = f"left-list-{self.tag}"
        space = self.course_space(
            teacher,
            course_list(
                {"lo_id": "lo1", "activity_ids": [], "removed_activity_ids": [activity]}
            ),
        )
        self.assertEqual(self.course_lists(admin, activity), 1)
        # The teacher was the last local member: Synapse drops the space's state.
        self.leave(teacher, space)
        self.assertEqual(self.course_lists(admin, activity), 1)
        # A record built from nothing finds the left space in the change record.
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM pangea_activity_course_list WHERE room_id = %s", (space,)
            )
            cur.execute("DELETE FROM pangea_activity_course_list_position")
        self.assertEqual(self.course_lists(admin, activity), 1)
        # Once the change record no longer reaches the leave, a rebuild keeps
        # the rows it already holds for the left space.
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM current_state_delta_stream WHERE stream_id < "
                "(SELECT MAX(stream_id) FROM current_state_delta_stream)"
            )
            cur.execute("UPDATE pangea_activity_course_list_position SET position = 1")
        self.assertEqual(self.course_lists(admin, activity), 1)
        self.purge(admin, space)
        self.assertEqual(self.course_lists(admin, activity), 0)
        # A list edit elsewhere leaves its rows (they count for nothing); the
        # next whole build deletes them.
        self.course_space(teacher, course_list({"lo_id": "lo1", "activity_ids": []}))
        self.course_lists(admin, activity)
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM pangea_activity_course_list WHERE room_id = %s",
                (space,),
            )
            self.assertEqual(cur.fetchone()[0], 1)
            cur.execute("DELETE FROM pangea_activity_course_list_position")
        # This whole build reads the purged space's changes, whose events the
        # purge deleted, as a server's first build reads every space purged
        # before it. Since the change record was cut back above, it reads only
        # this test's changes, so only its own errors are checked.
        errors = len(self.module_errors())
        self.assertEqual(self.course_lists(admin, activity), 0)
        self.assertEqual(len(self.module_errors()), errors, self.module_errors())
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM pangea_activity_course_list WHERE room_id = %s",
                (space,),
            )
            self.assertEqual(cur.fetchone()[0], 0)

    async def test_a_space_purged_before_the_next_read_is_no_gap(self) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        _, teacher = await self.new_user("teacher")
        activity = f"purged-list-{self.tag}"
        self.course_lists(admin, activity)  # the list record is current
        space = self.course_space(
            teacher, course_list({"lo_id": "lo1", "activity_ids": [activity]})
        )
        self.put(
            teacher,
            space,
            "pangea.teacher_mode",
            "",
            {"enabled": True, "pinned_activities_by_objective": {"lo1": [activity]}},
        )
        # Deleted and purged with no read between: Synapse keeps the space's
        # state changes but not the events they name, as for every space
        # purged before a server's first read.
        self.purge(admin, space)
        self.assertEqual(self.course_lists(admin, activity), 0)
        # A purged space counts for nothing, so its lost events are no gap.
        self.assertEqual(self.module_errors(), [])

    async def test_the_course_list_record_rebuilds_whole(self) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        _, teacher = await self.new_user("teacher")
        activity = f"rebuild-list-{self.tag}"
        self.course_space(
            teacher, course_list({"lo_id": "lo1", "activity_ids": [activity]})
        )
        self.assertEqual(self.course_lists(admin, activity), 1)
        # A record never built (as when course lists are first read) is
        # built whole from every list the server holds.
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM pangea_activity_course_list")
            cur.execute("DELETE FROM pangea_activity_course_list_position")
        self.assertEqual(self.course_lists(admin, activity), 1)

    async def test_a_reader_of_older_code_never_skips_list_changes(self) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        _, teacher = await self.new_user("teacher")
        activity = f"older-{self.tag}"
        self.course_lists(admin, activity)  # makes the tables
        space = self.course_space(
            teacher, course_list({"lo_id": "lo1", "activity_ids": []})
        )
        self.put(
            teacher,
            space,
            COURSE_LIST,
            "",
            course_list({"lo_id": "lo1", "activity_ids": [activity]}, revision=2),
        )
        # A worker on the module's older code catches up the session rooms
        # only: it moves their position and not the course lists'.
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE pangea_activity_session_room_position SET position = "
                "(SELECT MAX(stream_id) FROM current_state_delta_stream)"
            )
        self.assertEqual(self.course_lists(admin, activity), 1)

    async def test_pins_count_and_only_cms_shaped_ids_are_read(self) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        _, teacher = await self.new_user("teacher")
        pinned, loose = f"pinned-{self.tag}", f"loose-{self.tag}"
        space = self.course_space(
            teacher,
            # A list the app would refuse (bad version, a duplicate Can-Do,
            # an id that is not text) still counts the ids in its shape.
            {
                "version": 9,
                "missions": [
                    {"lo_id": "lo1", "activity_ids": [loose, 3, None, "", "a b"]},
                    {"lo_id": "lo1", "activity_ids": "x"},
                    "junk",
                ],
            },
        )
        self.assertEqual(self.course_lists(admin, loose), 1)
        # An id no list could record is refused, never read as unused.
        self.assertEqual(
            self.call("in_use", admin, {"activity_id": "a b"}).status_code, 400
        )
        # Teacher-mode pins name activities too (the app shows them when a
        # course has no valid list).
        self.put(
            teacher,
            space,
            "pangea.teacher_mode",
            "",
            {
                "enabled": True,
                "pinned_activities_by_objective": {"lo1": [pinned], "lo2": "y"},
            },
        )
        self.assertEqual(self.course_lists(admin, pinned), 1)
        # One space naming an id in both its list and its pins is one space.
        self.put(
            teacher,
            space,
            COURSE_LIST,
            "",
            course_list({"lo_id": "lo1", "activity_ids": [pinned]}),
        )
        self.assertEqual(self.course_lists(admin, pinned), 1)
        self.assertEqual(self.course_lists(admin, loose), 0)
        self.put(teacher, space, "pangea.teacher_mode", "", {"enabled": False})
        self.assertEqual(self.course_lists(admin, pinned), 1)
        self.put(teacher, space, COURSE_LIST, "", {})
        self.assertEqual(self.course_lists(admin, pinned), 0)

    async def test_a_can_do_counts_in_lists_shown_or_removed_and_in_pins(
        self,
    ) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        _, teacher = await self.new_user("teacher")
        shown, removed, pinned, added = (
            f"{k}-{self.tag}" for k in ("shown", "removed", "pinned", "added")
        )
        for can_do in (shown, removed, pinned, added):
            self.assertEqual(self.can_do_lists(admin, can_do), 0)
        # A Can-Do with no activities at all still counts.
        content = course_list(
            {"lo_id": shown, "activity_ids": []},
            removed=[{"lo_id": removed, "activity_ids": [], "shown_count": 0}],
        )
        space = self.course_space(teacher, content)
        self.course_space(teacher, content)
        self.put(
            teacher,
            space,
            "pangea.teacher_mode",
            "",
            {"enabled": True, "pinned_activities_by_objective": {pinned: [], shown: 3}},
        )
        # Named in one space's list and its pins, it is still one space.
        self.assertEqual(self.can_do_lists(admin, shown), 2)
        self.assertEqual(self.can_do_lists(admin, removed), 2)
        self.assertEqual(self.can_do_lists(admin, pinned), 1)
        # An edit a moment ago counts; what it dropped no longer does.
        self.put(
            teacher,
            space,
            COURSE_LIST,
            "",
            course_list({"lo_id": added, "activity_ids": []}, revision=2),
        )
        self.assertEqual(self.can_do_lists(admin, added), 1)
        self.assertEqual(self.can_do_lists(admin, removed), 1)
        # A malformed list still counts the Can-Dos in its shape.
        self.put(
            teacher,
            space,
            COURSE_LIST,
            "",
            {"version": 9, "missions": ["junk", {"lo_id": 4}, {"lo_id": removed}]},
        )
        self.assertEqual(self.can_do_lists(admin, removed), 2)
        self.assertEqual(self.can_do_lists(admin, added), 0)
        self.assertEqual(self.module_errors(), [])

    async def test_a_can_do_in_a_space_everyone_left_counts_until_purged(
        self,
    ) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        _, teacher = await self.new_user("teacher")
        can_do = f"left-can-do-{self.tag}"
        space = self.course_space(
            teacher, course_list({"lo_id": can_do, "activity_ids": []})
        )
        self.leave(teacher, space)
        self.assertEqual(self.can_do_lists(admin, can_do), 1)
        self.purge(admin, space)
        self.assertEqual(self.can_do_lists(admin, can_do), 0)

    async def test_a_server_with_only_the_activity_record_builds_the_can_dos(
        self,
    ) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        _, teacher = await self.new_user("teacher")
        can_do, activity = f"upgrade-{self.tag}", f"upgrade-activity-{self.tag}"
        self.can_do_lists(admin, can_do)  # makes the tables
        # As on the first read after an upgrade: the activity record exists,
        # the Can-Do record has never been built.
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM pangea_can_do_course_list")
            cur.execute("DELETE FROM pangea_can_do_course_list_position")
        self.course_space(
            teacher, course_list({"lo_id": can_do, "activity_ids": [activity]})
        )
        # The activity read moves only its own position.
        self.assertEqual(self.course_lists(admin, activity), 1)
        self.assertEqual(self.can_do_lists(admin, can_do), 1)

    async def test_escapes_postgres_refuses_are_rewritten_and_no_other(
        self,
    ) -> None:
        from synapse_pangea_chat.activity_usage import activity_usage as module

        await self.setup_server()
        cases = [
            (r'{"a":"x\u0000y"}', {"a": "x_y"}),
            (r'{"a":"\u0000\u0000\u0000\u0000"}', {"a": "____"}),
            (r'{"a":"\\u0000"}', {"a": "\\u0000"}),
            (r'{"a":"\\\u0000"}', {"a": "\\_"}),
            (r'{"a":"\\\\\u0000"}', {"a": "\\\\_"}),
            (r'{"a":"\ud800"}', {"a": "_"}),
            (r'{"a":"\uDC00x"}', {"a": "_x"}),
            (r'{"a":"\ud83d\ude00"}', {"a": "__"}),
            (r'{"\u0000k":1}', {"_k": 1}),
            (r'{"a":"\u00e9\n"}', {"a": "\u00e9\n"}),
        ]
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            for raw, expected in cases:
                cur.execute(
                    f"SELECT {module._jsonb('x.t')} FROM (SELECT %s::text AS t) x",
                    (raw,),
                )
                self.assertEqual(cur.fetchone()[0], expected, raw)

    async def test_an_event_with_a_nul_escape_still_counts(self) -> None:
        await self.setup_server()
        _, admin = await self.new_user("admin", admin=True)
        _, teacher = await self.new_user("teacher")
        activity, plain = f"nul-{self.tag}", f"plain-{self.tag}"
        mission = {
            "lo_id": "lo1",
            "activity_ids": [activity],
            "note": "a\u0000b \U0001f600",
        }
        self.course_space(teacher, course_list(mission))
        self.course_space(
            teacher, course_list({"lo_id": "lo1", "activity_ids": [plain]})
        )
        # A session plan with the same escape counts too, and stops nothing.
        room = self.session(teacher, activity, None)
        self.put(teacher, room, PLAN, "", {"activity_id": activity, "mode": "a\u0000"})
        self.assertEqual(
            self.uses(admin, activity),
            {"activity_id": activity, "session_rooms": 1, "course_lists": 1},
        )
        self.assertEqual(self.course_lists(admin, plain), 1)
        self.assertIn(activity, self.full_read(admin))
        with psycopg2.connect(self.database_url) as conn, conn.cursor() as cur:
            # The list and the later plan are stored with the escape
            # Postgres refuses in JSON.
            cur.execute(
                "SELECT COUNT(*) FROM event_json "
                "WHERE strpos(json, %s) > 0 AND strpos(json, %s) > 0",
                (activity, "\\u0000"),
            )
            self.assertEqual(cur.fetchone()[0], 2)


def course_list(
    *missions: Dict[str, Any],
    removed: Optional[List[Dict[str, Any]]] = None,
    revision: int = 1,
) -> Dict[str, Any]:
    content: Dict[str, Any] = {
        "version": 1,
        "revision": revision,
        "missions": list(missions),
    }
    if removed is not None:
        content["removed_missions"] = removed
    return content
