import asyncio
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests
from psycopg2 import connect

from .base_e2e import SERVER_NAME, BaseSynapseE2ETest


class _DeleteUserHelpers:
    _SCHEDULE_TABLE = "pangea_delete_user_schedule"

    def _delete_user_url(self) -> str:
        return f"{self.server_url}/_synapse/client/pangea/v1/delete_user"

    def _login_url(self) -> str:
        return f"{self.server_url}/_matrix/client/v3/login"

    def _insert_threepid(self, user_id: str, address: str) -> None:
        conn = connect(self.database_url)
        try:
            conn.autocommit = True
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO user_threepids (medium, address, user_id, validated_at, added_at)
                VALUES (%s, %s, %s, %s, %s)
                """,
                ("email", address, user_id, 1, 1),
            )
            cursor.close()
        finally:
            conn.close()

    def _count_threepids(self, user_id: str) -> int:
        conn = connect(self.database_url)
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COUNT(*) FROM user_threepids WHERE user_id = %s",
                (user_id,),
            )
            row = cursor.fetchone()
            cursor.close()
            return row[0] if row else 0
        finally:
            conn.close()

    def _insert_external_id(
        self,
        user_id: str,
        auth_provider: str,
        external_id: str,
    ) -> None:
        conn = connect(self.database_url)
        try:
            conn.autocommit = True
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO user_external_ids (auth_provider, external_id, user_id)
                VALUES (%s, %s, %s)
                """,
                (auth_provider, external_id, user_id),
            )
            cursor.close()
        finally:
            conn.close()

    def _count_external_ids(self, user_id: str) -> int:
        conn = connect(self.database_url)
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COUNT(*) FROM user_external_ids WHERE user_id = %s",
                (user_id,),
            )
            row = cursor.fetchone()
            cursor.close()
            return row[0] if row else 0
        finally:
            conn.close()

    def _insert_schedule(self, user_id: str, execute_at_ms: int) -> None:
        conn = connect(self.database_url)
        try:
            conn.autocommit = True
            cursor = conn.cursor()
            cursor.execute(
                f"""
                INSERT INTO {self._SCHEDULE_TABLE}
                    (user_id, execute_at_ms, requested_at_ms, requested_by, requested_by_admin)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (user_id, execute_at_ms, 1, user_id, False),
            )
            cursor.close()
        finally:
            conn.close()

    def _schedule_table_exists(self) -> bool:
        conn = connect(self.database_url)
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_name = %s",
                (self._SCHEDULE_TABLE,),
            )
            row = cursor.fetchone()
            cursor.close()
            return row is not None
        finally:
            conn.close()

    def _count_schedules(self, user_id: str) -> int:
        conn = connect(self.database_url)
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT COUNT(*) FROM {self._SCHEDULE_TABLE} WHERE user_id = %s",
                (user_id,),
            )
            row = cursor.fetchone()
            cursor.close()
            return row[0] if row else 0
        finally:
            conn.close()


class TestDeleteUserE2E(_DeleteUserHelpers, BaseSynapseE2ETest):
    """The endpoint's contract, with the default 7-day delay and a dead CMS.

    No schedule made here comes due while the class runs, so the background
    processor never touches one; a test's schedule moves only when it acts.
    """

    _MODULE_CONFIG = {
        "cms_base_url": "http://127.0.0.1:9",
        "cms_service_api_key": "test-key",
    }

    async def test_delete_user_self_schedule_then_force(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)

        user_id, access_token = await self.new_user("selfdelete", password="pw1")

        self._insert_threepid(user_id, f"selfdelete_{self.tag}@example.com")
        self._insert_external_id(
            user_id,
            "oidc",
            f"selfdelete-external-id-{self.tag}",
        )
        self.assertEqual(self._count_threepids(user_id), 1)
        self.assertEqual(self._count_external_ids(user_id), 1)

        response = requests.post(
            self._delete_user_url(),
            headers={"Authorization": f"Bearer {access_token}"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"], "Delete scheduled")
        self.assertEqual(response.json()["action"], "schedule")
        self.assertEqual(response.json()["user_id"], user_id)
        self.assertEqual(self._count_schedules(user_id), 1)

        login_response = requests.post(
            self._login_url(),
            json={
                "type": "m.login.password",
                "user": self.localpart("selfdelete"),
                "password": "pw1",
            },
        )
        self.assertEqual(login_response.status_code, 200)

        force_response = requests.post(
            self._delete_user_url(),
            json={"action": "force"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        self.assertEqual(force_response.status_code, 200)
        self.assertEqual(force_response.json()["message"], "Deleted")
        self.assertEqual(force_response.json()["action"], "force")
        self.assertEqual(force_response.json()["deleted_threepids"], 1)
        self.assertEqual(force_response.json()["deleted_external_ids"], 1)
        self.assertEqual(self._count_threepids(user_id), 0)
        self.assertEqual(self._count_external_ids(user_id), 0)
        self.assertEqual(self._count_schedules(user_id), 0)

        login_response = requests.post(
            self._login_url(),
            json={
                "type": "m.login.password",
                "user": self.localpart("selfdelete"),
                "password": "pw1",
            },
        )
        self.assertNotEqual(login_response.status_code, 200)

    async def test_delete_user_admin_can_cancel_and_force_target_schedule(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)

        _, admin_token = await self.new_user("admin", admin=True, password="pw1")
        target_user_id, _ = await self.new_user("target", password="pw2")
        self._insert_threepid(target_user_id, f"target_{self.tag}@example.com")
        self._insert_external_id(
            target_user_id,
            "oidc",
            f"target-external-id-{self.tag}",
        )
        self.assertEqual(self._count_threepids(target_user_id), 1)
        self.assertEqual(self._count_external_ids(target_user_id), 1)

        response = requests.post(
            self._delete_user_url(),
            json={"user_id": target_user_id},
            headers={"Authorization": f"Bearer {admin_token}"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"], "Delete scheduled")
        self.assertEqual(response.json()["action"], "schedule")
        self.assertEqual(response.json()["user_id"], target_user_id)
        self.assertEqual(self._count_schedules(target_user_id), 1)

        cancel_response = requests.post(
            self._delete_user_url(),
            json={"action": "cancel", "user_id": target_user_id},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(cancel_response.status_code, 200)
        self.assertEqual(cancel_response.json()["action"], "cancel")
        self.assertTrue(cancel_response.json()["canceled"])
        self.assertEqual(self._count_schedules(target_user_id), 0)

        force_without_schedule_response = requests.post(
            self._delete_user_url(),
            json={"action": "force", "user_id": target_user_id},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(force_without_schedule_response.status_code, 400)

        reschedule_response = requests.post(
            self._delete_user_url(),
            json={"user_id": target_user_id},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(reschedule_response.status_code, 200)
        self.assertEqual(self._count_schedules(target_user_id), 1)

        force_response = requests.post(
            self._delete_user_url(),
            json={"action": "force", "user_id": target_user_id},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(force_response.status_code, 200)
        self.assertEqual(force_response.json()["action"], "force")
        self.assertEqual(force_response.json()["deleted_threepids"], 1)
        self.assertEqual(force_response.json()["deleted_external_ids"], 1)
        self.assertEqual(self._count_threepids(target_user_id), 0)
        self.assertEqual(self._count_external_ids(target_user_id), 0)
        self.assertEqual(self._count_schedules(target_user_id), 0)

        login_response = requests.post(
            self._login_url(),
            json={
                "type": "m.login.password",
                "user": self.localpart("target"),
                "password": "pw2",
            },
        )
        self.assertNotEqual(login_response.status_code, 200)

    async def test_delete_user_rejects_non_local_target(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)

        _, admin_token = await self.new_user("admin2", admin=True, password="pw1")

        response = requests.post(
            self._delete_user_url(),
            json={"user_id": "@remote:other.domain"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("local users", response.json().get("error", ""))

    async def test_delete_user_non_admin_cannot_target_another_user(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)

        _, user1_token = await self.new_user("user1", password="pw1")
        user2_id, _ = await self.new_user("user2", password="pw2")

        response = requests.post(
            self._delete_user_url(),
            json={"user_id": user2_id},
            headers={"Authorization": f"Bearer {user1_token}"},
        )

        self.assertEqual(response.status_code, 403)
        self.assertIn("server admin required", response.json().get("error", ""))

    async def test_delete_user_succeeds_when_cms_unavailable(self):
        """Dead CMS URL → account still deactivated."""
        await self.homeserver(module_config=self._MODULE_CONFIG)

        _, access_token = await self.new_user("deadcms", password="pw1")

        requests.post(
            self._delete_user_url(),
            headers={"Authorization": f"Bearer {access_token}"},
        )
        force = requests.post(
            self._delete_user_url(),
            json={"action": "force"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        self.assertEqual(force.status_code, 200)

        login_response = requests.post(
            self._login_url(),
            json={
                "type": "m.login.password",
                "user": self.localpart("deadcms"),
                "password": "pw1",
            },
        )
        self.assertNotEqual(login_response.status_code, 200)


class TestDeleteUserProcessor(_DeleteUserHelpers, BaseSynapseE2ETest):
    """The background processor, running every second over a 3-second delay.

    It acts on every due schedule on the server, so each test asserts only on
    the schedule it made, and a schedule another test left behind changes
    nothing it checks.
    """

    _MODULE_CONFIG = {
        "delete_user_schedule_delay_seconds": 3,
        "delete_user_processor_interval_seconds": 1,
    }

    async def test_scheduled_delete_executes_with_short_config_delay(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)

        user_id, access_token = await self.new_user("scheduleduser", password="pw1")

        self._insert_threepid(user_id, f"scheduled_{self.tag}@example.com")
        self._insert_external_id(
            user_id,
            "oidc",
            f"scheduled-external-id-{self.tag}",
        )
        self.assertEqual(self._count_threepids(user_id), 1)
        self.assertEqual(self._count_external_ids(user_id), 1)

        schedule_response = requests.post(
            self._delete_user_url(),
            headers={"Authorization": f"Bearer {access_token}"},
        )
        self.assertEqual(schedule_response.status_code, 200)
        self.assertEqual(schedule_response.json()["action"], "schedule")
        self.assertEqual(self._count_schedules(user_id), 1)

        await asyncio.sleep(6)

        self.assertEqual(self._count_threepids(user_id), 0)
        self.assertEqual(self._count_external_ids(user_id), 0)
        self.assertEqual(self._count_schedules(user_id), 0)

        login_response = requests.post(
            self._login_url(),
            json={
                "type": "m.login.password",
                "user": self.localpart("scheduleduser"),
                "password": "pw1",
            },
        )
        self.assertNotEqual(login_response.status_code, 200)

    async def test_scheduled_delete_for_missing_user_stops_retrying(self):
        """Schedule for an already-deleted user must fail terminally, not retry forever.

        Regression test for the staging incident where a schedule for a user
        whose row was already gone retried every processor interval for days
        with "404: No row found (users)".
        """
        await self.homeserver(module_config=self._MODULE_CONFIG)

        # Wait for the background processor loop to create the schedule
        # table, then plant a due schedule for a user that does not exist.
        for _ in range(30):
            if self._schedule_table_exists():
                break
            await asyncio.sleep(1)
        else:
            self.fail("Schedule table was never created")

        ghost_user_id = f"@{self.localpart('ghostuser')}:{SERVER_NAME}"
        self._insert_schedule(ghost_user_id, execute_at_ms=1)
        self.assertEqual(self._count_schedules(ghost_user_id), 1)

        # The schedule must be dropped as terminally failed. Without
        # bounded retries the row is re-inserted every cycle forever.
        for _ in range(30):
            if self._count_schedules(ghost_user_id) == 0:
                break
            await asyncio.sleep(1)
        else:
            self.fail("Schedule for missing user was still being retried")

        # It must stay gone across further processor cycles (i.e. it was
        # not re-inserted by another retry).
        await asyncio.sleep(3)
        self.assertEqual(self._count_schedules(ghost_user_id), 0)


class _CourseHelpers:
    """A course space, as the dashboard counts one: a space carrying a course
    plan, whose teachers are its joined members at power level 100."""

    def _headers(self, token: str) -> Dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def _create_course(
        self,
        token: str,
        plan: Optional[Dict[str, Any]] = None,
        levels: Optional[Dict[str, int]] = None,
    ) -> str:
        initial_state: List[Dict[str, Any]] = []
        if plan is not None:
            initial_state.append(
                {"type": "pangea.course_plan", "state_key": "", "content": plan}
            )
        body: Dict[str, Any] = {
            "preset": "public_chat",
            "creation_content": {"type": "m.space"},
            "initial_state": initial_state,
        }
        if levels is not None:
            body["power_level_content_override"] = {"users": levels}
        response = requests.post(
            f"{self.server_url}/_matrix/client/v3/createRoom",
            headers=self._headers(token),
            json=body,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["room_id"]

    def _join(self, room_id: str, token: str) -> None:
        response = requests.post(
            f"{self.server_url}/_matrix/client/v3/join/{quote(room_id, safe='')}",
            headers=self._headers(token),
        )
        self.assertEqual(response.status_code, 200, response.text)

    def _make_teacher(self, room_id: str, user_id: str, token: str) -> None:
        url = (
            f"{self.server_url}/_matrix/client/v3/rooms/{quote(room_id, safe='')}"
            "/state/m.room.power_levels/"
        )
        content = requests.get(url, headers=self._headers(token)).json()
        content["users"] = {**content.get("users", {}), user_id: 100}
        response = requests.put(url, headers=self._headers(token), json=content)
        self.assertEqual(response.status_code, 200, response.text)

    def _post_delete(self, token: str, action: str) -> requests.Response:
        return requests.post(
            self._delete_user_url(),
            json={"action": action},
            headers=self._headers(token),
        )

    def _can_log_in(self, name: str, password: str) -> bool:
        response = requests.post(
            self._login_url(),
            json={
                "type": "m.login.password",
                "user": self.localpart(name),
                "password": password,
            },
        )
        return response.status_code == 200

    def _assert_only_teacher(self, response: requests.Response) -> None:
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["errcode"], "PANGEA_ONLY_TEACHER")
        self.assertEqual(response.json()["error"], "only_teacher")


class TestDeleteUserOnlyTeacherE2E(
    _CourseHelpers, _DeleteUserHelpers, BaseSynapseE2ETest
):
    """The only teacher of a course cannot delete her account (#464): the
    check runs in the delete step itself, so it cannot race another delete."""

    _MODULE_CONFIG = TestDeleteUserE2E._MODULE_CONFIG
    _PLAN = {"uuid": "plan-464"}

    async def test_only_teacher_is_refused_and_keeps_her_account(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        teacher_id, token = await self.new_user("soleteacher", password="pw1")
        student_id, student_token = await self.new_user("student", password="pw2")
        course = self._create_course(token, self._PLAN)
        self._join(course, student_token)

        self.assertEqual(self._post_delete(token, "schedule").status_code, 200)
        self._assert_only_teacher(self._post_delete(token, "force"))

        # Refused before anything was touched: she still signs in, and no
        # schedule is left to carry the delete out later.
        self.assertTrue(self._can_log_in("soleteacher", "pw1"))
        self.assertEqual(self._count_schedules(teacher_id), 0)

    async def test_the_only_owner_is_refused_while_only_admins_stay(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        owner_id, owner_token = await self.new_user("soleowner", password="pw1")
        admin_id, admin_token = await self.new_user("coadmin", password="pw2")
        course = self._create_course(owner_token, self._PLAN, {owner_id: 150})
        self._join(course, admin_token)
        self._make_teacher(course, admin_id, owner_token)

        self.assertEqual(self._post_delete(owner_token, "schedule").status_code, 200)
        self._assert_only_teacher(self._post_delete(owner_token, "force"))
        self.assertTrue(self._can_log_in("soleowner", "pw1"))

    async def test_co_teacher_deletes_then_the_last_is_refused(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        first_id, first_token = await self.new_user("first", password="pw1")
        second_id, second_token = await self.new_user("second", password="pw2")
        course = self._create_course(first_token, self._PLAN)
        self._join(course, second_token)
        self._make_teacher(course, second_id, first_token)

        self.assertEqual(self._post_delete(first_token, "schedule").status_code, 200)
        self.assertEqual(self._post_delete(first_token, "force").status_code, 200)
        self.assertFalse(self._can_log_in("first", "pw1"))

        # The first teacher is deactivated but may not have been parted from
        # the course yet; she no longer counts as the other teacher.
        self.assertEqual(self._post_delete(second_token, "schedule").status_code, 200)
        self._assert_only_teacher(self._post_delete(second_token, "force"))
        self.assertTrue(self._can_log_in("second", "pw2"))

    async def test_last_two_teachers_deleting_together_exactly_one_succeeds(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        first_id, first_token = await self.new_user("racea", password="pw1")
        second_id, second_token = await self.new_user("raceb", password="pw2")
        course = self._create_course(first_token, self._PLAN)
        self._join(course, second_token)
        self._make_teacher(course, second_id, first_token)
        for token in (first_token, second_token):
            self.assertEqual(self._post_delete(token, "schedule").status_code, 200)

        responses = await asyncio.gather(
            asyncio.to_thread(self._post_delete, first_token, "force"),
            asyncio.to_thread(self._post_delete, second_token, "force"),
        )

        codes = sorted(r.status_code for r in responses)
        self.assertEqual(codes, [200, 409], [r.text for r in responses])
        self._assert_only_teacher(next(r for r in responses if r.status_code == 409))
        still_active = [
            self._can_log_in("racea", "pw1"),
            self._can_log_in("raceb", "pw2"),
        ]
        self.assertEqual(sorted(still_active), [False, True])

    async def test_admin_of_a_space_without_a_course_plan_may_delete(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        _, token = await self.new_user("spaceadmin", password="pw1")
        self._create_course(token, plan=None)

        self.assertEqual(self._post_delete(token, "schedule").status_code, 200)
        self.assertEqual(self._post_delete(token, "force").status_code, 200)

    async def test_server_admin_deleting_the_only_teacher_is_refused(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        _, admin_token = await self.new_user("srvadmin", admin=True, password="pw1")
        teacher_id, token = await self.new_user("adminsole", password="pw2")
        self._create_course(token, self._PLAN)

        requests.post(
            self._delete_user_url(),
            json={"user_id": teacher_id},
            headers=self._headers(admin_token),
        )
        response = requests.post(
            self._delete_user_url(),
            json={"action": "force", "user_id": teacher_id},
            headers=self._headers(admin_token),
        )
        self._assert_only_teacher(response)
        self.assertTrue(self._can_log_in("adminsole", "pw2"))


class TestDeleteUserOnlyTeacherProcessor(
    _CourseHelpers, _DeleteUserHelpers, BaseSynapseE2ETest
):
    """A scheduled delete that comes due runs the same check."""

    _MODULE_CONFIG = TestDeleteUserProcessor._MODULE_CONFIG

    async def test_scheduled_delete_of_the_only_teacher_is_dropped(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        teacher_id, token = await self.new_user("scheduledsole", password="pw1")
        self._create_course(token, {"uuid": "plan-464-scheduled"})

        self.assertEqual(self._post_delete(token, "schedule").status_code, 200)
        self.assertEqual(self._count_schedules(teacher_id), 1)

        # Due after 3 s; the processor runs every second. Refused for good:
        # the schedule is dropped at once, not retried.
        for _ in range(30):
            if self._count_schedules(teacher_id) == 0:
                break
            await asyncio.sleep(1)
        else:
            self.fail("The only teacher's schedule was never processed")
        await asyncio.sleep(2)
        self.assertEqual(self._count_schedules(teacher_id), 0)
        self.assertTrue(self._can_log_in("scheduledsole", "pw1"))
        self.assertTrue(
            any(
                "only teacher" in line and teacher_id in line
                for line in self.server_log()
            ),
            "the refused scheduled delete was not logged",
        )


class TestOnlyTeacherLeaveE2E(_CourseHelpers, _DeleteUserHelpers, BaseSynapseE2ETest):
    """The only teacher of a course cannot leave it either (#466), with the
    answer account delete gives."""

    _MODULE_CONFIG = TestDeleteUserE2E._MODULE_CONFIG
    _PLAN = {"uuid": "plan-466"}

    def _leave(self, room_id: str, token: str) -> requests.Response:
        return requests.post(
            f"{self.server_url}/_matrix/client/v3/rooms/"
            f"{quote(room_id, safe='')}/leave",
            headers=self._headers(token),
            json={},
        )

    def _membership(self, room_id: str, user_id: str, token: str) -> str:
        response = requests.get(
            f"{self.server_url}/_matrix/client/v3/rooms/{quote(room_id, safe='')}"
            f"/state/m.room.member/{quote(user_id, safe='')}",
            headers=self._headers(token),
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["membership"]

    async def test_only_teacher_is_refused_and_stays_in_the_course(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        teacher_id, token = await self.new_user("leavesole")
        course = self._create_course(token, self._PLAN)

        self._assert_only_teacher(self._leave(course, token))
        self.assertEqual(self._membership(course, teacher_id, token), "join")

    async def test_co_teacher_leaves_then_the_last_is_refused(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        first_id, first_token = await self.new_user("leavefirst")
        second_id, second_token = await self.new_user("leavesecond")
        course = self._create_course(first_token, self._PLAN)
        self._join(course, second_token)
        self._make_teacher(course, second_id, first_token)

        response = self._leave(course, second_token)
        self.assertEqual(response.status_code, 200, response.text)
        self._assert_only_teacher(self._leave(course, first_token))
        self.assertEqual(self._membership(course, first_id, first_token), "join")

    async def test_the_only_owner_is_refused_until_another_owner_stays(self):
        # The app makes a course's creator its owner, a level above admin.
        await self.homeserver(module_config=self._MODULE_CONFIG)
        owner_id, owner_token = await self.new_user("leaveowner")
        admin_id, admin_token = await self.new_user("leaveadmin")
        course = self._create_course(owner_token, self._PLAN, {owner_id: 150})
        self._join(course, admin_token)
        self._make_teacher(course, admin_id, owner_token)

        self._assert_only_teacher(self._leave(course, owner_token))
        self.assertEqual(self._membership(course, owner_id, owner_token), "join")

        response = self._set_level(course, owner_token, admin_id, 150)
        self.assertEqual(response.status_code, 200, response.text)
        response = self._leave(course, owner_token)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_a_deleted_co_teacher_no_longer_counts(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        first_id, first_token = await self.new_user("leavedel1", password="pw1")
        second_id, second_token = await self.new_user("leavedel2")
        course = self._create_course(first_token, self._PLAN)
        self._join(course, second_token)
        self._make_teacher(course, second_id, first_token)

        self.assertEqual(self._post_delete(first_token, "schedule").status_code, 200)
        self.assertEqual(self._post_delete(first_token, "force").status_code, 200)

        self._assert_only_teacher(self._leave(course, second_token))

    def _set_level(self, room_id: str, token: str, user_id: str, level: int):
        url = (
            f"{self.server_url}/_matrix/client/v3/rooms/{quote(room_id, safe='')}"
            "/state/m.room.power_levels/"
        )
        content = requests.get(url, headers=self._headers(token)).json()
        content["users"] = {**content.get("users", {}), user_id: level}
        return requests.put(url, headers=self._headers(token), json=content)

    async def test_only_teacher_may_not_step_down(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        teacher_id, token = await self.new_user("stepsole")
        course = self._create_course(token, self._PLAN)

        self._assert_only_teacher(self._set_level(course, token, teacher_id, 50))

    async def test_co_teacher_steps_down_then_the_last_may_not(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        first_id, first_token = await self.new_user("stepfirst")
        second_id, second_token = await self.new_user("stepsecond")
        course = self._create_course(first_token, self._PLAN)
        self._join(course, second_token)
        self._make_teacher(course, second_id, first_token)

        response = self._set_level(course, second_token, second_id, 0)
        self.assertEqual(response.status_code, 200, response.text)
        self._assert_only_teacher(self._set_level(course, first_token, first_id, 0))

    async def test_the_only_teacher_may_hand_over_in_one_change(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        teacher_id, token = await self.new_user("handteacher")
        student_id, student_token = await self.new_user("handstudent")
        course = self._create_course(token, self._PLAN)
        self._join(course, student_token)

        url = (
            f"{self.server_url}/_matrix/client/v3/rooms/{quote(course, safe='')}"
            "/state/m.room.power_levels/"
        )
        content = requests.get(url, headers=self._headers(token)).json()
        content["users"] = {**content["users"], student_id: 100, teacher_id: 0}
        response = requests.put(url, headers=self._headers(token), json=content)
        self.assertEqual(response.status_code, 200, response.text)
        response = self._leave(course, token)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_the_only_teacher_may_lower_another_member(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        _, token = await self.new_user("lowerteacher")
        student_id, student_token = await self.new_user("lowerstudent")
        course = self._create_course(token, self._PLAN)
        self._join(course, student_token)

        for level in (50, 0):
            response = self._set_level(course, token, student_id, level)
            self.assertEqual(response.status_code, 200, response.text)

    async def test_a_student_leaves_as_before(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        _, token = await self.new_user("leaveteacher")
        _, student_token = await self.new_user("leavestudent")
        course = self._create_course(token, self._PLAN)
        self._join(course, student_token)

        response = self._leave(course, student_token)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_the_only_teacher_may_leave_a_space_without_a_course_plan(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        _, token = await self.new_user("leaveplain")
        space = self._create_course(token, plan=None)

        response = self._leave(space, token)
        self.assertEqual(response.status_code, 200, response.text)

    async def test_deleting_the_course_still_removes_its_only_teacher(self):
        await self.homeserver(module_config=self._MODULE_CONFIG)
        teacher_id, token = await self.new_user("leavedelroom")
        course = self._create_course(token, self._PLAN)

        response = requests.post(
            f"{self.server_url}/_synapse/client/pangea/v1/delete_room",
            headers=self._headers(token),
            json={"room_id": course},
        )
        self.assertEqual(response.status_code, 200, response.text)
        joined = requests.get(
            f"{self.server_url}/_matrix/client/v3/joined_rooms",
            headers=self._headers(token),
        ).json()["joined_rooms"]
        self.assertNotIn(course, joined)
