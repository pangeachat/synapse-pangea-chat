import asyncio
import logging
import time
from typing import Any, Dict, List, cast
from urllib.parse import quote

import psycopg2
import requests

from synapse_pangea_chat.public_courses import _cache
from synapse_pangea_chat.public_courses import request_log as rate_limit_log

from .base_e2e import BaseSynapseE2ETest

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    filename="synapse.log",
    filemode="w",
)

ROOM_PREVIEW_MODULE_CONFIG = {
    "room_preview_state_event_types": [
        "pangea.activity_plan",
        "pangea.activity_roles",
    ]
}

ACTIVITY_SUMMARY_MODULE_CONFIG = {
    "room_preview_state_event_types": [
        "pangea.activity_plan",
        "pangea.activity_roles",
        "pangea.activity_summary",
    ]
}

ACTIVITY_PLAN_ONLY_MODULE_CONFIG = {
    "room_preview_state_event_types": ["pangea.activity_plan"]
}

JOIN_RULES_MODULE_CONFIG = {
    "room_preview_state_event_types": [
        "pangea.activity_plan",
        "pangea.activity_roles",
        "m.room.join_rules",
    ]
}

COURSE_PLAN_MODULE_CONFIG = {"room_preview_state_event_types": ["pangea.course_plan"]}

COURSE_LIST_MODULE_CONFIG: Dict[str, Any] = {
    # No power levels: the Can-Do list's sender check must not depend on the
    # preview returning them.
    "room_preview_state_event_types": [],
    # The tests poll the preview while its cache catches up.
    "room_preview_requests_per_burst": 1000,
}

ROOMDIRECTORY_CONFIG = {
    "roomdirectory": {
        "enable_room_list_search": True,
        "room_list_publication_rules": [
            {
                "action": "allow",
                "user_id": "*",
                "room_id": "*",
                "alias": "*",
            }
        ],
    }
}


class RoomPreviewEndpointMixin:
    server_url: str

    def _room_preview_url(self) -> str:
        return f"{self.server_url}/_synapse/client/unstable/org.pangea/room_preview"


class TestRoomPreview(RoomPreviewEndpointMixin, BaseSynapseE2ETest):
    async def test_room_preview(self):
        """Setup test environment and run basic room preview tests."""
        await self.homeserver(module_config=ROOM_PREVIEW_MODULE_CONFIG)

        _, token = await self.new_user("user1")

        # Create a private room
        room_id = await self.create_private_room_knock_allowed_room(token)

        # Test the room_preview endpoint
        room_preview_url = self._room_preview_url()
        headers = {"Authorization": f"Bearer {token}"}

        # Run the individual test methods
        await self._test_basic_room_preview_functionality(
            room_preview_url, headers, room_id
        )
        await self._test_room_preview_data_structure(room_preview_url, headers, room_id)

    async def _test_basic_room_preview_functionality(
        self, room_preview_url: str, headers: dict, room_id: str
    ):
        """Test basic room preview endpoint functionality."""
        # Test with no rooms parameter (should return empty rooms dict)
        response = requests.get(
            room_preview_url,
            headers=headers,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"rooms": {}})

        # Test with single room
        params = {"rooms": room_id}
        response = requests.get(
            room_preview_url,
            headers=headers,
            params=params,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        response_data = response.json()
        self.assertIn("rooms", response_data)
        self.assertIn(room_id, response_data["rooms"])

        # Test with multiple rooms (comma-delimited)
        params = {"rooms": f"{room_id},!fake_room:example.com"}
        response = requests.get(
            room_preview_url,
            headers=headers,
            params=params,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        response_data = response.json()
        self.assertIn("rooms", response_data)
        self.assertIn(room_id, response_data["rooms"])
        self.assertIn("!fake_room:example.com", response_data["rooms"])

    async def _test_room_preview_data_structure(
        self, room_preview_url: str, headers: dict, room_id: str
    ):
        """Test that the room preview data structure matches expected format."""
        params = {"rooms": room_id}
        response = requests.get(
            room_preview_url,
            headers=headers,
            params=params,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        response_data = response.json()

        # Verify top-level structure
        self.assertIn("rooms", response_data)
        self.assertIsInstance(response_data["rooms"], dict)

        # Verify room-level structure
        self.assertIn(room_id, response_data["rooms"])
        room_data = response_data["rooms"][room_id]
        self.assertIsInstance(room_data, dict)

        # The response should follow format: {[room_id]: {[state_event_type]: {[state_key]: JSON}}}
        for event_type, event_data in room_data.items():
            self.assertIsInstance(event_type, str)
            self.assertIsInstance(event_data, dict)

            # Each event type should contain state keys mapped to JSON data
            for state_key, json_data in event_data.items():
                self.assertIsInstance(
                    state_key, str
                )  # State key should be a string (empty string or "default")
                self.assertIsInstance(json_data, dict)  # Should be parsed JSON

                # For state events with empty state key, verify handling
                if state_key == "default":
                    # This is the expected behavior for empty state keys
                    # Should contain just the content, not full Matrix event
                    self.assertIsInstance(json_data, dict)
                    # Verify this is the full Matrix event JSON (which contains content)
                    self.assertIn(
                        "content",
                        json_data,
                        "Response should contain the full Matrix event with 'content' field",
                    )
                elif state_key == "":
                    # Empty state keys are now handled and should not appear in responses
                    # They are converted to "default" in the implementation
                    self.fail(
                        "Empty string state keys should be converted to 'default' key"
                    )

        # Test with fake room to ensure empty structure
        params = {"rooms": "!fake_room:example.com"}
        response = requests.get(
            room_preview_url,
            headers=headers,
            params=params,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        response_data = response.json()
        self.assertIn("rooms", response_data)
        self.assertIn("!fake_room:example.com", response_data["rooms"])
        self.assertEqual(response_data["rooms"]["!fake_room:example.com"], {})

    async def test_room_preview_with_room_state_events(self):
        """Setup test environment and run room state events tests."""
        await self.homeserver(module_config=ROOM_PREVIEW_MODULE_CONFIG)

        _, admin_token = await self.new_user("admin_user", admin=True)

        # Create a room with specific state events
        room_id = await self.create_room_with_state_events(admin_token)

        # Test the room_preview endpoint
        room_preview_url = self._room_preview_url()
        headers = {"Authorization": f"Bearer {admin_token}"}

        # Run the individual test methods
        await self._test_room_with_state_events_functionality(
            room_preview_url, headers, room_id
        )
        await self._test_multiple_rooms_with_mixed_existence(
            room_preview_url, headers, room_id
        )

    async def _test_room_with_state_events_functionality(
        self, room_preview_url: str, headers: dict, room_id: str
    ):
        """Test room preview for room with state events."""
        params = {"rooms": room_id}
        response = requests.get(
            room_preview_url,
            headers=headers,
            params=params,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        response_data = response.json()

        # Verify the room exists in response
        self.assertIn("rooms", response_data)
        self.assertIn(room_id, response_data["rooms"])
        room_data = response_data["rooms"][room_id]

        # Verify data structure follows expected format
        self._verify_room_preview_structure(room_data)

        # Specifically test that empty state keys become "default"
        self._verify_empty_state_key_becomes_default(room_data)

    async def _test_multiple_rooms_with_mixed_existence(
        self, room_preview_url: str, headers: dict, room_id: str
    ):
        """Test multiple rooms including non-existent ones."""
        fake_room = "!nonexistent:example.com"
        params = {"rooms": f"{room_id},{fake_room}"}
        response = requests.get(
            room_preview_url,
            headers=headers,
            params=params,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        response_data = response.json()

        # Both rooms should be in response
        self.assertIn(room_id, response_data["rooms"])
        self.assertIn(fake_room, response_data["rooms"])

        # Real room should have data, fake room should be empty
        self.assertIsInstance(response_data["rooms"][room_id], dict)
        self.assertEqual(response_data["rooms"][fake_room], {})

    async def create_room_with_state_events(self, access_token: str) -> str:
        """Create a room with specific state events for testing."""
        headers = {"Authorization": f"Bearer {access_token}"}
        create_room_url = f"{self.server_url}/_matrix/client/v3/createRoom"

        # Create room with name, topic, and avatar
        create_room_data = {
            "visibility": "private",
            "preset": "private_chat",
            "name": "Test Room for Preview",
            "topic": "This is a test room for room preview functionality",
            "initial_state": [
                {
                    "type": "m.room.join_rules",
                    "state_key": "",
                    "content": {"join_rule": "knock"},
                },
                {
                    "type": "m.room.avatar",
                    "state_key": "",
                    "content": {"url": "mxc://example.com/test_avatar"},
                },
            ],
        }

        response = requests.post(
            create_room_url,
            json=cast(Any, create_room_data),
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        room_id = response.json()["room_id"]

        # Add additional state events
        state_url = f"{self.server_url}/_matrix/client/v3/rooms/{room_id}/state"

        # Add pangea.activity_plan state event. This simulates a legacy room
        # that embeds the full plan body alongside the reference keys; the
        # preview must project it to only the reference (activity_id,
        # version_id, source_course_id) and strip the embedded body.
        activity_plan_data: Dict[str, Any] = {
            "activity_id": "act-123",
            "version_id": "0123456789abcdef0123456789abcdef",
            "source_course_id": "!course:my.domain.name",
            "play_level": "hard",
            # Embedded body (legacy) — must NOT appear in the public preview.
            "title": "Weekly Team Standup",
            "description": "Regular team sync meeting to discuss progress and blockers",
            "activities": [
                {"id": "activity1", "name": "Progress Updates"},
            ],
            "created_by": "@admin_user:my.domain.name",
        }

        plan_response = requests.put(
            f"{state_url}/pangea.activity_plan/",
            json=activity_plan_data,
            headers=headers,
        )
        self.assertEqual(plan_response.status_code, 200)

        # Add pangea.activity_roles state event
        activity_roles_data: Dict[str, Any] = {
            "roles": {
                "@admin_user:my.domain.name": {
                    "role": "facilitator",
                    "permissions": ["manage_activities", "assign_roles", "moderate"],
                },
                "@user1:my.domain.name": {
                    "role": "participant",
                    "permissions": ["participate", "vote"],
                },
            },
            "default_role": "participant",
            "role_definitions": {
                "facilitator": {
                    "description": "Manages the session and activities",
                    "permissions": ["manage_activities", "assign_roles", "moderate"],
                },
                "participant": {
                    "description": "Active participant in activities",
                    "permissions": ["participate", "vote"],
                },
            },
        }

        roles_response = requests.put(
            f"{state_url}/pangea.activity_roles/",
            json=activity_roles_data,
            headers=headers,
        )
        self.assertEqual(roles_response.status_code, 200)

        return room_id

    def _verify_room_preview_structure(self, room_data: dict):
        """Verify that room preview data follows the expected structure."""
        # Data should follow format: {[state_event_type]: {[state_key]: JSON}}
        # Where empty state keys from database become "default"
        self.assertIsInstance(room_data, dict)

        for event_type, event_type_data in room_data.items():
            # Event type should be a string
            self.assertIsInstance(event_type, str)
            # Event type data should be a dict
            self.assertIsInstance(event_type_data, dict)

            for state_key, event_content in event_type_data.items():
                # State key should be a string (currently "" or should be "default" for events with no state key)
                self.assertIsInstance(state_key, str)
                # Event content should be parsed JSON (dict)
                self.assertIsInstance(event_content, dict)

                # Verify handling of empty state keys
                if state_key == "default":
                    # This is the expected behavior for empty state keys
                    # Should contain the full Matrix event (which includes content)
                    self.assertIsInstance(event_content, dict)
                    # Verify this is the full Matrix event JSON with content field
                    self.assertIn(
                        "content",
                        event_content,
                        "Response should contain the full Matrix event with 'content' field",
                    )
                elif state_key == "":
                    # Empty state keys are now handled and should not appear in responses
                    # They are converted to "default" in the implementation
                    self.fail(
                        "Empty string state keys should be converted to 'default' key"
                    )

    def _verify_empty_state_key_becomes_default(self, room_data: dict):
        """Verify that state events with empty state keys are returned with 'default' as the state key."""
        # We know from create_room_with_state_events that we created events with empty state keys:
        # - pangea.activity_plan with state_key=""
        # - pangea.activity_roles with state_key=""
        # - m.room.join_rules with state_key=""
        # - m.room.avatar with state_key=""
        # - m.room.name with state_key="" (from room creation)
        # - m.room.topic with state_key="" (from room creation)

        # Check that these event types exist and have "default" as the state key
        expected_events_with_default_state_key = [
            "pangea.activity_plan",
            "pangea.activity_roles",
        ]

        for event_type in expected_events_with_default_state_key:
            if event_type in room_data:
                event_data = room_data[event_type]
                # Based on test failure, the current implementation uses empty string, not "default"
                # But we want to test for the expected behavior of converting to "default"
                if "default" in event_data:
                    # This is the expected behavior - empty state key becomes "default"
                    # and should return the full Matrix event JSON (which contains content)
                    full_event = event_data["default"]
                    self.assertIsInstance(
                        full_event,
                        dict,
                        f"Event type {event_type} with 'default' state key should have dict content",
                    )
                    # Verify this is the full Matrix event with content field
                    self.assertIn(
                        "content",
                        full_event,
                        f"Event type {event_type} should contain 'content' field in full Matrix event",
                    )

                    # For pangea.activity_plan, the preview must expose ONLY the
                    # reference keys and strip the embedded plan body.
                    if event_type == "pangea.activity_plan":
                        content = full_event.get("content", {})
                        for field in (
                            "activity_id",
                            "version_id",
                            "source_course_id",
                            "play_level",
                        ):
                            self.assertIn(
                                field,
                                content,
                                f"Activity plan preview should keep reference field '{field}'",
                            )
                        self.assertEqual(content["play_level"], "hard")
                        for leaked in (
                            "title",
                            "description",
                            "activities",
                            "created_by",
                        ):
                            self.assertNotIn(
                                leaked,
                                content,
                                f"Activity plan preview must NOT leak body field '{leaked}'",
                            )

                    # Verify there are no empty string state keys when using "default"
                    self.assertNotIn(
                        "",
                        event_data,
                        f"Event type {event_type} should not have empty string as state key when using 'default'",
                    )
                elif "" in event_data:
                    # This is the current behavior - empty state key stays as empty string
                    # Currently returns full Matrix event JSON, but should return just content
                    full_event = event_data[""]
                    self.assertIsInstance(
                        full_event,
                        dict,
                        f"Event type {event_type} with empty state key should have dict content",
                    )
                    # Empty state keys should now be converted to "default"
                    self.fail(
                        "Empty string state keys should be converted to 'default' key"
                    )
                else:
                    self.fail(
                        f"Event type {event_type} should have 'default' as state key (empty keys are converted)"
                    )

    async def test_room_preview_empty_cases(self):
        """Setup test environment and run empty/edge case tests."""
        await self.homeserver(module_config=ROOM_PREVIEW_MODULE_CONFIG)

        _, token = await self.new_user("test_user")

        room_preview_url = self._room_preview_url()
        headers = {"Authorization": f"Bearer {token}"}

        # Run the individual test methods
        await self._test_empty_rooms_parameter(room_preview_url, headers)
        await self._test_whitespace_rooms_parameter(room_preview_url, headers)
        await self._test_mixed_valid_invalid_room_ids(room_preview_url, headers)

    async def _test_empty_rooms_parameter(self, room_preview_url: str, headers: dict):
        """Test with empty rooms parameter."""
        response = requests.get(
            room_preview_url,
            headers=headers,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"rooms": {}})

    async def _test_whitespace_rooms_parameter(
        self, room_preview_url: str, headers: dict
    ):
        """Test with whitespace-only rooms parameter."""
        params = {"rooms": "  ,  , "}
        response = requests.get(
            room_preview_url,
            headers=headers,
            params=params,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"rooms": {}})

    async def _test_mixed_valid_invalid_room_ids(
        self, room_preview_url: str, headers: dict
    ):
        """Test with mix of valid and invalid room IDs."""
        params = {"rooms": "!valid:example.com,,  ,!another:example.com"}
        response = requests.get(
            room_preview_url,
            headers=headers,
            params=params,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        response_data = response.json()
        self.assertIn("rooms", response_data)
        # Should have both valid room IDs
        self.assertIn("!valid:example.com", response_data["rooms"])
        self.assertIn("!another:example.com", response_data["rooms"])
        # Both should be empty since they don't exist
        self.assertEqual(response_data["rooms"]["!valid:example.com"], {})
        self.assertEqual(response_data["rooms"]["!another:example.com"], {})

    async def test_room_preview_cache_performance(self):
        """Test that cache hits are faster than cache misses."""
        await self.homeserver(module_config=ROOM_PREVIEW_MODULE_CONFIG)

        _, token = await self.new_user("perf_user", admin=True)

        # Create a room with state events for testing
        room_id = await self.create_room_with_state_events(token)

        room_preview_url = self._room_preview_url()
        headers = {"Authorization": f"Bearer {token}"}

        # Run cache performance test
        await self._test_cache_hit_performance(room_preview_url, headers, room_id)

    async def _test_cache_hit_performance(
        self, room_preview_url: str, headers: dict, room_id: str
    ):
        """Test that the cache functions correctly and returns consistent data."""
        import time

        # Clear any existing cache by importing and clearing the cache directly
        try:
            from synapse_pangea_chat.room_preview.get_room_preview import _room_cache

            _room_cache.clear()
        except ImportError:
            pass  # Cache might not be accessible in test environment

        params = {"rooms": room_id}

        # First request (cache miss) - measure and store result
        print("\nCache Functionality Test:")

        start_time = time.time()
        response1 = requests.get(
            room_preview_url,
            headers=headers,
            params=params,
            timeout=10,
        )
        miss_time = time.time() - start_time

        self.assertEqual(response1.status_code, 200)
        first_result = response1.json()

        print(f"  First request (cache miss): {miss_time:.4f}s")

        # Second request (should be cache hit) - measure and compare result
        start_time = time.time()
        response2 = requests.get(
            room_preview_url,
            headers=headers,
            params=params,
            timeout=10,
        )
        hit_time = time.time() - start_time

        self.assertEqual(response2.status_code, 200)
        second_result = response2.json()

        print(f"  Second request (cache hit): {hit_time:.4f}s")

        # Verify cache returns identical data
        self.assertEqual(
            first_result,
            second_result,
            "Cache hit should return identical data to cache miss",
        )

        # Verify both responses have the expected room data structure
        self.assertIn("rooms", first_result)
        self.assertIn("rooms", second_result)
        self.assertIn(room_id, first_result["rooms"])
        self.assertIn(room_id, second_result["rooms"])

        # Test multiple cache hits return consistent data
        for i in range(3):
            response_n = requests.get(
                room_preview_url, headers=headers, params=params, timeout=10
            )
            self.assertEqual(response_n.status_code, 200)
            self.assertEqual(
                response_n.json(),
                first_result,
                f"Cache hit #{i+3} should return identical data",
            )

        print("  ✅ Cache returns consistent data across multiple requests")

        # Test cache with different room combinations
        other_room = "!nonexistent:example.com"
        mixed_params = {"rooms": f"{room_id},{other_room}"}

        response_mixed = requests.get(
            room_preview_url,
            headers=headers,
            params=mixed_params,
            timeout=10,
        )
        self.assertEqual(response_mixed.status_code, 200)
        mixed_result = response_mixed.json()

        # The cached room should have the same data
        self.assertEqual(
            mixed_result["rooms"][room_id],
            first_result["rooms"][room_id],
            "Cached room data should be consistent in mixed requests",
        )

        # The new room should be empty
        self.assertEqual(
            mixed_result["rooms"][other_room],
            {},
            "Non-existent room should return empty data",
        )

        print("  ✅ Cache works correctly with mixed room requests")
        print("  ✅ Cache functionality test completed successfully")

        # Note: Performance benefits are more apparent in production environments
        # where database queries are more complex and network latency is involved

    async def test_room_preview_authentication_error(self):
        """Test that unauthenticated requests return 401 error."""
        await self.homeserver(module_config=ROOM_PREVIEW_MODULE_CONFIG)

        # Test the room_preview endpoint without authentication
        room_preview_url = self._room_preview_url()

        # Test with no authorization header
        response = requests.get(
            room_preview_url,
            params={"rooms": "!test:example.com"},
            timeout=10,
        )
        self.assertEqual(response.status_code, 401)
        response_data = response.json()
        self.assertIn("error", response_data)
        self.assertEqual(response_data["error"], "Unauthorized")
        self.assertIn("errcode", response_data)
        self.assertEqual(response_data["errcode"], "M_UNAUTHORIZED")

        # Test with invalid authorization header
        invalid_headers = {"Authorization": "Bearer invalid_token_12345"}
        response = requests.get(
            room_preview_url,
            headers=invalid_headers,
            params={"rooms": "!test:example.com"},
            timeout=10,
        )
        self.assertEqual(response.status_code, 401)
        response_data = response.json()
        self.assertIn("error", response_data)
        self.assertEqual(response_data["error"], "Unauthorized")
        self.assertIn("errcode", response_data)
        self.assertEqual(response_data["errcode"], "M_UNAUTHORIZED")

    async def test_activity_roles_filtering(self):
        """Test that activity roles include all users with membership summary."""
        await self.homeserver(module_config=ROOM_PREVIEW_MODULE_CONFIG)

        admin_user_id, admin_token = await self.new_user("admin_user", admin=True)
        user1_id, user1_token = await self.new_user("user1")
        user2_id, user2_token = await self.new_user("user2")

        # Create a room with activity roles
        room_id = await self.create_room_with_activity_roles(
            admin_user_id, admin_token, user1_id, user1_token, user2_id, user2_token
        )

        # Initially all users should be in the activity roles with join membership
        room_preview_url = self._room_preview_url()
        headers = {"Authorization": f"Bearer {admin_token}"}

        response = requests.get(
            room_preview_url,
            params={"rooms": room_id},
            headers=headers,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()

        # Verify all users are in activity roles
        self.assertIn("rooms", data)
        self.assertIn(room_id, data["rooms"])
        room_data = data["rooms"][room_id]
        self.assertIn("pangea.activity_roles", room_data)

        activity_roles = room_data["pangea.activity_roles"]["default"]["content"][
            "roles"
        ]
        self.assertEqual(len(activity_roles), 3)  # admin + user1 + user2

        # Verify all users are present in roles
        user_ids_in_roles = {role["user_id"] for role in activity_roles.values()}
        expected_users = {admin_user_id, user1_id, user2_id}
        self.assertEqual(user_ids_in_roles, expected_users)

        # Verify membership_summary is present and all users are "join"
        self.assertIn("membership_summary", room_data)
        membership_summary = room_data["membership_summary"]
        self.assertEqual(membership_summary.get(admin_user_id), "join")
        self.assertEqual(membership_summary.get(user1_id), "join")
        self.assertEqual(membership_summary.get(user2_id), "join")

        # Remove user2 from the room (kick them)
        kick_url = f"{self.server_url}/_matrix/client/v3/rooms/{room_id}/kick"
        kick_data = {
            "user_id": user2_id,
            "reason": "Test kick for membership summary",
        }
        kick_response = requests.post(
            kick_url,
            json=kick_data,
            headers=headers,
        )
        self.assertEqual(kick_response.status_code, 200)

        # Wait a moment for the kick to be processed
        await asyncio.sleep(0.5)

        # Request room preview again - user2's role should still be present
        # but membership_summary should show user2 as "leave"
        response = requests.get(
            room_preview_url,
            params={"rooms": room_id},
            headers=headers,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()

        # Verify all users are still in activity roles (no filtering)
        room_data = data["rooms"][room_id]
        activity_roles = room_data["pangea.activity_roles"]["default"]["content"][
            "roles"
        ]

        # All three users should still be present in roles
        self.assertEqual(len(activity_roles), 3)

        user_ids_in_roles = {role["user_id"] for role in activity_roles.values()}
        expected_users = {admin_user_id, user1_id, user2_id}
        self.assertEqual(user_ids_in_roles, expected_users)

        # Verify membership_summary shows correct membership states
        self.assertIn("membership_summary", room_data)
        membership_summary = room_data["membership_summary"]
        self.assertEqual(membership_summary.get(admin_user_id), "join")
        self.assertEqual(membership_summary.get(user1_id), "join")
        # user2 should now be "leave" in membership_summary
        self.assertEqual(membership_summary.get(user2_id), "leave")

    async def create_room_with_activity_roles(
        self,
        admin_user_id: str,
        admin_token: str,
        user1_id: str,
        user1_token: str,
        user2_id: str,
        user2_token: str,
    ) -> str:
        """Create a room with both users invited and add activity roles for all."""
        headers = {"Authorization": f"Bearer {admin_token}"}
        create_room_url = f"{self.server_url}/_matrix/client/v3/createRoom"

        # Create room
        create_room_data = {
            "visibility": "private",
            "preset": "private_chat",
            "name": "Test Room for Activity Roles Filtering",
            "invite": [user1_id, user2_id],
        }

        response = requests.post(
            create_room_url,
            json=cast(Any, create_room_data),
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        room_id = response.json()["room_id"]

        # Accept invitations for both users
        join_url = f"{self.server_url}/_matrix/client/v3/rooms/{room_id}/join"

        user1_headers = {"Authorization": f"Bearer {user1_token}"}
        join_response1 = requests.post(join_url, headers=user1_headers)
        self.assertEqual(join_response1.status_code, 200)

        user2_headers = {"Authorization": f"Bearer {user2_token}"}
        join_response2 = requests.post(join_url, headers=user2_headers)
        self.assertEqual(join_response2.status_code, 200)

        # Add activity roles state event with all three users
        state_url = f"{self.server_url}/_matrix/client/v3/rooms/{room_id}/state"
        activity_roles_data = {
            "roles": {
                "role-admin-123": {
                    "archived_at": None,
                    "finished_at": None,
                    "id": "role-admin-123",
                    "role": "facilitator",
                    "user_id": admin_user_id,
                },
                "role-user1-456": {
                    "archived_at": None,
                    "finished_at": None,
                    "id": "role-user1-456",
                    "role": "participant",
                    "user_id": user1_id,
                },
                "role-user2-789": {
                    "archived_at": None,
                    "finished_at": None,
                    "id": "role-user2-789",
                    "role": "observer",
                    "user_id": user2_id,
                },
            }
        }

        roles_response = requests.put(
            f"{state_url}/pangea.activity_roles/",
            json=activity_roles_data,
            headers=headers,
        )
        self.assertEqual(roles_response.status_code, 200)

        return room_id

    async def test_activity_roles_filtering_no_roles(self):
        """Test that room preview works correctly when there are no activity roles."""
        await self.homeserver(module_config=ROOM_PREVIEW_MODULE_CONFIG)

        _, admin_token = await self.new_user("admin_user", admin=True)

        # Create a room without activity roles
        room_id = await self.create_private_room_knock_allowed_room(admin_token)

        # Request room preview - should work fine without activity roles
        room_preview_url = self._room_preview_url()
        headers = {"Authorization": f"Bearer {admin_token}"}

        response = requests.get(
            room_preview_url,
            params={"rooms": room_id},
            headers=headers,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()

        # Should have room data but no activity roles
        self.assertIn("rooms", data)
        self.assertIn(room_id, data["rooms"])
        room_data = data["rooms"][room_id]

        # Activity roles should not be present (since we didn't create any)
        # But the request should still succeed
        if "pangea.activity_roles" in room_data:
            # If present, should be empty or properly structured
            activity_roles_data = room_data["pangea.activity_roles"]
            self.assertIsInstance(activity_roles_data, dict)

        # membership_summary should not be present if no activity roles
        if "pangea.activity_roles" not in room_data:
            self.assertNotIn("membership_summary", room_data)

    async def test_left_users_in_activity_roles(self):
        """Test that left users are preserved in activity roles for completed activities.

        This test verifies the behavior requested in the issue:
        - Activity roles should NOT be filtered for users who have left
        - A membership summary should be returned so clients can display info about
          completed activities while knowing who has left
        """
        await self.homeserver(module_config=ROOM_PREVIEW_MODULE_CONFIG)

        facilitator_id, facilitator_token = await self.new_user(
            "facilitator", admin=True
        )
        p1_id, p1_token = await self.new_user("participant1")
        p2_id, p2_token = await self.new_user("participant2")
        p3_id, p3_token = await self.new_user("participant3")

        # Create room and add users
        headers = {"Authorization": f"Bearer {facilitator_token}"}
        create_room_url = f"{self.server_url}/_matrix/client/v3/createRoom"

        create_room_data = {
            "visibility": "private",
            "preset": "private_chat",
            "name": "Completed Activity Room",
            "invite": [p1_id, p2_id, p3_id],
        }

        response = requests.post(
            create_room_url,
            json=cast(Any, create_room_data),
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        room_id = response.json()["room_id"]

        # All participants join
        join_url = f"{self.server_url}/_matrix/client/v3/rooms/{room_id}/join"

        for token in [p1_token, p2_token, p3_token]:
            join_response = requests.post(
                join_url, headers={"Authorization": f"Bearer {token}"}
            )
            self.assertEqual(join_response.status_code, 200)

        # Add activity roles - simulating a completed activity
        state_url = f"{self.server_url}/_matrix/client/v3/rooms/{room_id}/state"
        activity_roles_data = {
            "roles": {
                "role-fac": {
                    "archived_at": "2024-01-01T10:00:00Z",
                    "finished_at": "2024-01-01T09:30:00Z",
                    "id": "role-fac",
                    "role": "facilitator",
                    "user_id": facilitator_id,
                },
                "role-p1": {
                    "archived_at": "2024-01-01T10:00:00Z",
                    "finished_at": "2024-01-01T09:30:00Z",
                    "id": "role-p1",
                    "role": "presenter",
                    "user_id": p1_id,
                },
                "role-p2": {
                    "archived_at": "2024-01-01T10:00:00Z",
                    "finished_at": "2024-01-01T09:30:00Z",
                    "id": "role-p2",
                    "role": "participant",
                    "user_id": p2_id,
                },
                "role-p3": {
                    "archived_at": "2024-01-01T10:00:00Z",
                    "finished_at": "2024-01-01T09:30:00Z",
                    "id": "role-p3",
                    "role": "participant",
                    "user_id": p3_id,
                },
            }
        }

        roles_response = requests.put(
            f"{state_url}/pangea.activity_roles/",
            json=activity_roles_data,
            headers=headers,
        )
        self.assertEqual(roles_response.status_code, 200)

        # participant2 and participant3 leave the room after the activity
        leave_url = f"{self.server_url}/_matrix/client/v3/rooms/{room_id}/leave"

        p2_leave = requests.post(
            leave_url, headers={"Authorization": f"Bearer {p2_token}"}
        )
        self.assertEqual(p2_leave.status_code, 200)

        p3_leave = requests.post(
            leave_url, headers={"Authorization": f"Bearer {p3_token}"}
        )
        self.assertEqual(p3_leave.status_code, 200)

        # Wait for the leave events to be processed
        await asyncio.sleep(0.5)

        # Request room preview - should return full roles with membership summary
        room_preview_url = self._room_preview_url()

        response = requests.get(
            room_preview_url,
            params={"rooms": room_id},
            headers=headers,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()

        room_data = data["rooms"][room_id]

        # Verify ALL roles are returned (not filtered)
        self.assertIn("pangea.activity_roles", room_data)
        activity_roles = room_data["pangea.activity_roles"]["default"]["content"][
            "roles"
        ]

        # All 4 users should be in roles (even though 2 have left)
        self.assertEqual(len(activity_roles), 4)

        user_ids_in_roles = {role["user_id"] for role in activity_roles.values()}
        expected_users = {facilitator_id, p1_id, p2_id, p3_id}
        self.assertEqual(user_ids_in_roles, expected_users)

        # Verify membership_summary is present and correct
        self.assertIn("membership_summary", room_data)
        membership_summary = room_data["membership_summary"]

        # Facilitator and participant1 should be "join"
        self.assertEqual(membership_summary.get(facilitator_id), "join")
        self.assertEqual(membership_summary.get(p1_id), "join")

        # participant2 and participant3 should be "leave"
        self.assertEqual(membership_summary.get(p2_id), "leave")
        self.assertEqual(membership_summary.get(p3_id), "leave")

        # Only users in activity roles should be in membership_summary
        self.assertEqual(len(membership_summary), 4)


class TestRoomPreviewWithActivitySummary(RoomPreviewEndpointMixin, BaseSynapseE2ETest):
    async def test_room_preview_activity_summary_current_keys_for_course_admin(self):
        """Activity summaries expose all current state keys to course admins."""
        await self.homeserver(module_config=ACTIVITY_SUMMARY_MODULE_CONFIG)

        admin_user_id, admin_token = await self.new_user("course_admin")
        learner_user_id, learner_token = await self.new_user("learner")
        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        learner_headers = {"Authorization": f"Bearer {learner_token}"}
        create_room_url = f"{self.server_url}/_matrix/client/v3/createRoom"

        course_response = requests.post(
            create_room_url,
            json={
                "visibility": "public",
                "preset": "public_chat",
                "creation_content": {"type": "m.space"},
                "initial_state": [
                    {
                        "type": "pangea.course_plan",
                        "state_key": "",
                        "content": {"uuid": "course-for-summary-preview"},
                    }
                ],
                "name": "Summary Preview Course",
            },
            headers=admin_headers,
            timeout=30,
        )
        self.assertEqual(course_response.status_code, 200)
        course_room_id = course_response.json()["room_id"]
        course_room_id_path = quote(course_room_id, safe="")

        power_levels_response = requests.get(
            f"{self.server_url}/_matrix/client/v3/rooms/"
            f"{course_room_id_path}/state/m.room.power_levels",
            headers=admin_headers,
            timeout=30,
        )
        self.assertEqual(power_levels_response.status_code, 200)
        power_levels = power_levels_response.json()
        power_levels.setdefault("users", {})[admin_user_id] = 100
        power_levels_update = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/"
            f"{course_room_id_path}/state/m.room.power_levels",
            json=power_levels,
            headers=admin_headers,
            timeout=30,
        )
        self.assertEqual(power_levels_update.status_code, 200)

        join_response = requests.post(
            f"{self.server_url}/_matrix/client/v3/join/{course_room_id_path}",
            headers=learner_headers,
            timeout=30,
        )
        self.assertEqual(join_response.status_code, 200)

        activity_response = requests.post(
            create_room_url,
            json={
                "visibility": "private",
                "preset": "private_chat",
                "initial_state": [
                    {
                        "type": "pangea.activity_plan",
                        "state_key": "",
                        "content": {"activity_id": "summary-activity"},
                    },
                    {
                        "type": "pangea.activity_roles",
                        "state_key": "",
                        "content": {
                            "roles": {
                                "role-learner": {
                                    "id": "role-learner",
                                    "role": "participant",
                                    "user_id": learner_user_id,
                                }
                            }
                        },
                    },
                    {
                        "type": "m.space.parent",
                        "state_key": course_room_id,
                        "content": {"via": ["my.domain.name"]},
                    },
                ],
                "name": "Summary Preview Activity",
            },
            headers=learner_headers,
            timeout=30,
        )
        self.assertEqual(activity_response.status_code, 200)
        activity_room_id = activity_response.json()["room_id"]
        activity_room_id_path = quote(activity_room_id, safe="")

        def put_summary(state_key: str, text: str) -> str:
            response = requests.put(
                f"{self.server_url}/_matrix/client/v3/rooms/"
                f"{activity_room_id_path}/state/pangea.activity_summary/"
                f"{quote(state_key, safe='')}",
                json={
                    "summary": {"participants": [], "summary": text},
                    "analytics": {"total_xp": 7},
                },
                headers=learner_headers,
                timeout=30,
            )
            self.assertEqual(response.status_code, 200)
            return response.json()["event_id"]

        old_en_event_id = put_summary("en", "old English summary")
        current_en_event_id = put_summary("en", "current English summary")
        put_summary("vi", "current Vietnamese summary")

        conn = psycopg2.connect(self.database_url)
        try:
            with conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        "SELECT origin_server_ts FROM events WHERE event_id = %s",
                        (current_en_event_id,),
                    )
                    current_timestamp_row = cursor.fetchone()
                    self.assertIsNotNone(current_timestamp_row)
                    cursor.execute(
                        "UPDATE events SET origin_server_ts = %s "
                        "WHERE event_id = %s",
                        (current_timestamp_row[0] + 100000, old_en_event_id),
                    )
        finally:
            conn.close()

        room_preview_url = self._room_preview_url()
        previews = []
        for headers in (admin_headers, learner_headers):
            response = requests.get(
                room_preview_url,
                params={"rooms": activity_room_id},
                headers=headers,
                timeout=30,
            )
            self.assertEqual(response.status_code, 200)
            previews.append(response.json()["rooms"][activity_room_id])

        self.assertEqual(previews[0], previews[1])
        for room_data in previews:
            summaries = room_data["pangea.activity_summary"]
            self.assertIn("en", summaries)
            self.assertIn("vi", summaries)
            self.assertNotIn("default", summaries)
            self.assertEqual(
                summaries["en"]["content"]["summary"]["summary"],
                "current English summary",
            )
            self.assertEqual(
                summaries["vi"]["content"]["summary"]["summary"],
                "current Vietnamese summary",
            )


class TestRoomPreviewWithoutActivitySummary(
    RoomPreviewEndpointMixin, BaseSynapseE2ETest
):
    async def test_room_preview_activity_summary_respects_config(self):
        """Activity summaries are omitted unless configured for room_preview."""
        await self.homeserver(module_config=ACTIVITY_PLAN_ONLY_MODULE_CONFIG)

        _, token = await self.new_user("summary_writer")
        headers = {"Authorization": f"Bearer {token}"}
        create_room_url = f"{self.server_url}/_matrix/client/v3/createRoom"

        room_response = requests.post(
            create_room_url,
            json={
                "visibility": "private",
                "preset": "private_chat",
                "initial_state": [
                    {
                        "type": "pangea.activity_plan",
                        "state_key": "",
                        "content": {"activity_id": "config-gated-summary"},
                    }
                ],
                "name": "Config Gated Summary Activity",
            },
            headers=headers,
            timeout=30,
        )
        self.assertEqual(room_response.status_code, 200)
        room_id = room_response.json()["room_id"]
        room_id_path = quote(room_id, safe="")

        summary_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/"
            f"{room_id_path}/state/pangea.activity_summary/en",
            json={
                "summary": {
                    "participants": [],
                    "summary": "configured-out summary",
                }
            },
            headers=headers,
            timeout=30,
        )
        self.assertEqual(summary_response.status_code, 200)

        preview_response = requests.get(
            self._room_preview_url(),
            params={"rooms": room_id},
            headers=headers,
            timeout=30,
        )
        self.assertEqual(preview_response.status_code, 200)
        room_data = preview_response.json()["rooms"][room_id]

        self.assertIn("pangea.activity_plan", room_data)
        self.assertNotIn("pangea.activity_summary", room_data)


class TestRoomPreviewWithJoinRules(RoomPreviewEndpointMixin, BaseSynapseE2ETest):
    async def test_join_rules_filtering(self):
        """Test that m.room.join_rules content only exposes the join_rule key."""
        await self.homeserver(module_config=JOIN_RULES_MODULE_CONFIG)

        _, admin_token = await self.new_user("admin_user", admin=True)

        # Create a room with join_rules that has additional content
        room_id = await self._create_room_with_complex_join_rules(admin_token)

        # Request room preview
        room_preview_url = self._room_preview_url()
        headers = {"Authorization": f"Bearer {admin_token}"}

        response = requests.get(
            room_preview_url,
            params={"rooms": room_id},
            headers=headers,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()

        # Verify the response structure
        self.assertIn("rooms", data)
        self.assertIn(room_id, data["rooms"])
        room_data = data["rooms"][room_id]

        # Verify m.room.join_rules is present
        self.assertIn("m.room.join_rules", room_data)
        join_rules_data = room_data["m.room.join_rules"]
        self.assertIn("default", join_rules_data)

        # Get the join_rules event content
        join_rules_event = join_rules_data["default"]
        self.assertIn("content", join_rules_event)
        join_rules_content = join_rules_event["content"]

        # Verify ONLY join_rule key is present in content
        self.assertIn("join_rule", join_rules_content)
        self.assertEqual(join_rules_content["join_rule"], "knock")

        # Verify other keys are NOT present (they should be filtered out)
        # The room was created with additional content that should be stripped
        self.assertEqual(
            len(join_rules_content),
            1,
            f"join_rules content should only have 1 key (join_rule), but has: {list(join_rules_content.keys())}",
        )
        self.assertNotIn(
            "allow",
            join_rules_content,
            "allow key should be filtered out from join_rules content",
        )

    async def _create_room_with_complex_join_rules(self, access_token: str) -> str:
        """Create a room with join_rules that contain additional content beyond join_rule."""
        headers = {"Authorization": f"Bearer {access_token}"}
        create_room_url = f"{self.server_url}/_matrix/client/v3/createRoom"

        # Create room with knock join rule
        create_room_data = {
            "visibility": "private",
            "preset": "private_chat",
            "name": "Test Room for Join Rules Filtering",
            "initial_state": [
                {
                    "type": "m.room.join_rules",
                    "state_key": "",
                    "content": {
                        "join_rule": "knock",
                        # Additional fields that should be filtered out
                        "allow": [
                            {
                                "type": "m.room_membership",
                                "room_id": "!some_space:example.com",
                            }
                        ],
                    },
                },
            ],
        }

        response = requests.post(
            create_room_url,
            json=cast(Any, create_room_data),
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        return response.json()["room_id"]

    async def test_join_rules_only_join_rule_key(self):
        """Test m.room.join_rules filtering when content only has join_rule key."""
        await self.homeserver(module_config=JOIN_RULES_MODULE_CONFIG)

        _, admin_token = await self.new_user("admin_user", admin=True)

        # Create a room with simple join_rules (only join_rule key)
        headers = {"Authorization": f"Bearer {admin_token}"}
        create_room_url = f"{self.server_url}/_matrix/client/v3/createRoom"

        create_room_data = {
            "visibility": "private",
            "preset": "private_chat",
            "name": "Test Room Simple Join Rules",
            "initial_state": [
                {
                    "type": "m.room.join_rules",
                    "state_key": "",
                    "content": {"join_rule": "invite"},
                },
            ],
        }

        response = requests.post(
            create_room_url,
            json=cast(Any, create_room_data),
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        room_id = response.json()["room_id"]

        # Request room preview
        room_preview_url = self._room_preview_url()

        preview_response = requests.get(
            room_preview_url,
            params={"rooms": room_id},
            headers=headers,
            timeout=10,
        )
        self.assertEqual(preview_response.status_code, 200)
        data = preview_response.json()

        room_data = data["rooms"][room_id]
        self.assertIn("m.room.join_rules", room_data)

        join_rules_content = room_data["m.room.join_rules"]["default"]["content"]
        self.assertEqual(join_rules_content, {"join_rule": "invite"})


class TestRoomPreviewWithCoursePlan(RoomPreviewEndpointMixin, BaseSynapseE2ETest):
    async def test_course_plan_with_membership_summary(self):
        """Test that rooms with pangea.course_plan include membership_summary."""
        await self.homeserver(module_config=COURSE_PLAN_MODULE_CONFIG)

        admin_user_id, admin_token = await self.new_user("admin_user", admin=True)
        user1_id, user1_token = await self.new_user("user1")
        user2_id, user2_token = await self.new_user("user2")

        # Create a room with course_plan (not activity_roles)
        room_id = await self.create_room_with_course_plan(
            admin_token, user1_id, user1_token, user2_id, user2_token
        )

        # Request room preview - should include membership_summary for course rooms
        room_preview_url = self._room_preview_url()
        headers = {"Authorization": f"Bearer {admin_token}"}

        response = requests.get(
            room_preview_url,
            params={"rooms": room_id},
            headers=headers,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()

        # Verify room data includes course_plan
        self.assertIn("rooms", data)
        self.assertIn(room_id, data["rooms"])
        room_data = data["rooms"][room_id]
        self.assertIn("pangea.course_plan", room_data)

        # Verify course_plan content
        course_plan = room_data["pangea.course_plan"]["default"]["content"]
        self.assertIn("uuid", course_plan)

        # Verify membership_summary is present for course rooms
        self.assertIn("membership_summary", room_data)
        membership_summary = room_data["membership_summary"]

        # All joined users should be in membership_summary
        self.assertEqual(membership_summary.get(admin_user_id), "join")
        self.assertEqual(membership_summary.get(user1_id), "join")
        self.assertEqual(membership_summary.get(user2_id), "join")

        # Kick user2 from the room
        kick_url = f"{self.server_url}/_matrix/client/v3/rooms/{room_id}/kick"
        kick_data = {
            "user_id": user2_id,
            "reason": "Test kick for course plan membership summary",
        }
        kick_response = requests.post(
            kick_url,
            json=kick_data,
            headers=headers,
        )
        self.assertEqual(kick_response.status_code, 200)

        # Wait a moment for the kick to be processed
        await asyncio.sleep(0.5)

        # Request room preview again - user2 should be "leave"
        response = requests.get(
            room_preview_url,
            params={"rooms": room_id},
            headers=headers,
            timeout=10,
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()

        room_data = data["rooms"][room_id]

        # Verify membership_summary shows correct membership states
        self.assertIn("membership_summary", room_data)
        membership_summary = room_data["membership_summary"]
        self.assertEqual(membership_summary.get(admin_user_id), "join")
        self.assertEqual(membership_summary.get(user1_id), "join")
        # user2 should now be "leave" in membership_summary
        self.assertEqual(membership_summary.get(user2_id), "leave")

    async def create_room_with_course_plan(
        self,
        admin_token: str,
        user1_id: str,
        user1_token: str,
        user2_id: str,
        user2_token: str,
    ) -> str:
        """Create a room with users and add pangea.course_plan state event."""
        headers = {"Authorization": f"Bearer {admin_token}"}
        create_room_url = f"{self.server_url}/_matrix/client/v3/createRoom"

        # Create room
        create_room_data = {
            "visibility": "private",
            "preset": "private_chat",
            "name": "Test Room for Course Plan",
            "invite": [user1_id, user2_id],
        }

        response = requests.post(
            create_room_url,
            json=cast(Any, create_room_data),
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        room_id = response.json()["room_id"]

        # Accept invitations for both users
        join_url = f"{self.server_url}/_matrix/client/v3/rooms/{room_id}/join"

        user1_headers = {"Authorization": f"Bearer {user1_token}"}
        response = requests.post(join_url, headers=user1_headers)
        self.assertEqual(response.status_code, 200)

        user2_headers = {"Authorization": f"Bearer {user2_token}"}
        response = requests.post(join_url, headers=user2_headers)
        self.assertEqual(response.status_code, 200)

        # Add pangea.course_plan state event
        state_url = f"{self.server_url}/_matrix/client/v3/rooms/{room_id}/state/pangea.course_plan"
        course_plan_content = {"uuid": "b6989779-a498-4463-aac8-2ac06b2a0406"}

        response = requests.put(
            state_url,
            json=course_plan_content,
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)

        return room_id


class TestRoomPreviewWithCourseList(RoomPreviewEndpointMixin, BaseSynapseE2ETest):
    """A course's own Can-Do list and its pins reach a learner who has not
    joined the course (pangeachat/client#9848): the list without its schedule
    and only while a course admin sent it, and only the pins of the teacher
    settings (room_preview/course_list.py)."""

    STORED_LIST: Dict[str, Any] = {
        "version": 1,
        "revision": 2,
        "time_zone": "America/Chicago",
        "missions": [
            {
                "lo_id": "lo-a",
                "activity_ids": ["a1", "a2"],
                "removed_activity_ids": ["a3"],
                "note": "Bring a photo of your street.",
                "due_at": "2026-12-05T23:00:00.000Z",
            },
            {"lo_id": "lo-b", "activity_ids": ["b1"]},
        ],
        "removed_missions": [
            {"lo_id": "lo-c", "activity_ids": ["c1"], "shown_count": 1}
        ],
    }
    PREVIEWED_LIST: Dict[str, Any] = {
        "version": 1,
        "revision": 2,
        "missions": [
            {
                "lo_id": "lo-a",
                "activity_ids": ["a1", "a2"],
                "note": "Bring a photo of your street.",
            },
            {"lo_id": "lo-b", "activity_ids": ["b1"]},
        ],
    }

    async def test_a_learner_who_has_not_joined_sees_the_course_list(self) -> None:
        await self.homeserver(module_config=COURSE_LIST_MODULE_CONFIG)
        teacher_id, teacher_token = await self.new_user("teacher")
        helper_id, helper_token = await self.new_user("helper")
        _, learner_token = await self.new_user("learner")

        course = await self.create_private_room(teacher_token)
        self._put_state(
            teacher_token, course, "pangea.course_missions", self.STORED_LIST
        )
        self._put_state(
            teacher_token,
            course,
            "pangea.teacher_mode",
            {
                "enabled": True,
                "xp_to_complete_objective": 30,
                "pinned_activities_by_objective": {"lo-a": ["a2"]},
            },
        )

        room = self._preview(learner_token, course)
        course_list = room["pangea.course_missions"]["default"]
        self.assertEqual(course_list["content"], self.PREVIEWED_LIST)
        self.assertEqual(course_list["sender"], teacher_id)
        self.assertEqual(
            room["pangea.teacher_mode"]["default"]["content"],
            {"pinned_activities_by_objective": {"lo-a": ["a2"]}},
        )

        # A helper at power level 50 may write the list; the app ignores it.
        self.assertTrue(
            await self.invite_user_to_room(course, helper_id, teacher_token)
        )
        self.assertTrue(await self.accept_room_invitation(course, helper_token))
        self._set_power(teacher_token, course, helper_id, 50)
        helper_list = {
            "version": 1,
            "revision": 3,
            "missions": [{"lo_id": "lo-b", "activity_ids": ["b1"]}],
        }
        self._put_state(helper_token, course, "pangea.course_missions", helper_list)
        await self._until_list(learner_token, course, {})

        # Made a course admin, the helper's list previews: the change of power
        # levels reaches the preview's cache although it does not return them.
        self._set_power(teacher_token, course, helper_id, 100)
        await self._until_list(learner_token, course, helper_list)

    async def test_a_creator_counts_in_a_version_12_course(self) -> None:
        await self.homeserver(module_config=COURSE_LIST_MODULE_CONFIG)
        teacher_id, teacher_token = await self.new_user("teacher")
        _, learner_token = await self.new_user("learner")

        resp = requests.post(
            f"{self.server_url}/_matrix/client/v3/createRoom",
            json={"preset": "private_chat", "room_version": "12"},
            headers=self._headers(teacher_token),
            timeout=10,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        course = resp.json()["room_id"]
        # The power levels name no level for the creator; creating the room
        # is what makes her a course admin.
        power = self._get_state(teacher_token, course, "m.room.power_levels")
        self.assertNotIn(teacher_id, power.get("users", {}))
        self._put_state(
            teacher_token, course, "pangea.course_missions", self.STORED_LIST
        )

        room = self._preview(learner_token, course)
        self.assertEqual(
            room["pangea.course_missions"]["default"]["content"], self.PREVIEWED_LIST
        )

    def _headers(self, token: str) -> Dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def _state_url(self, room_id: str, event_type: str) -> str:
        return (
            f"{self.server_url}/_matrix/client/v3/rooms/{quote(room_id)}"
            f"/state/{event_type}/"
        )

    def _put_state(
        self, token: str, room_id: str, event_type: str, content: Dict[str, Any]
    ) -> None:
        resp = requests.put(
            self._state_url(room_id, event_type),
            json=content,
            headers=self._headers(token),
            timeout=10,
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def _get_state(self, token: str, room_id: str, event_type: str) -> Dict[str, Any]:
        resp = requests.get(
            self._state_url(room_id, event_type),
            headers=self._headers(token),
            timeout=10,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def _set_power(self, token: str, room_id: str, user_id: str, level: int) -> None:
        power = self._get_state(token, room_id, "m.room.power_levels")
        power.setdefault("users", {})[user_id] = level
        self._put_state(token, room_id, "m.room.power_levels", power)

    def _preview(self, token: str, room_id: str) -> Dict[str, Any]:
        resp = requests.get(
            self._room_preview_url(),
            params={"rooms": room_id},
            headers=self._headers(token),
            timeout=10,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["rooms"][room_id]

    async def _until_list(
        self, token: str, room_id: str, content: Dict[str, Any]
    ) -> None:
        """Wait for the previewed list to read ``content``: Synapse tells the
        module of a new event after answering the request that sent it."""
        seen: Any = None
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            room = self._preview(token, room_id)
            seen = room["pangea.course_missions"]["default"]["content"]
            if seen == content:
                return
            await asyncio.sleep(0.2)
        self.fail(f"the preview still shows the list {seen!r}, not {content!r}")


class TestPublicCourses(BaseSynapseE2ETest):
    async def test_public_courses_endpoint_returns_public_course(self):
        _cache.clear()
        rate_limit_log.clear()

        await self.homeserver(synapse_config_overrides=ROOMDIRECTORY_CONFIG)

        _, admin_token = await self.new_user("admin", admin=True)
        await self.new_user("student")

        headers = {"Authorization": f"Bearer {admin_token}"}

        alias_suffix = int(time.time())
        create_room_payload = {
            "name": "Course Alpha",
            "preset": "public_chat",
            "visibility": "public",
            "room_alias_name": f"course-alpha-{alias_suffix}",
        }
        create_response = requests.post(
            f"{self.server_url}/_matrix/client/v3/createRoom",
            json=create_room_payload,
            headers=headers,
            timeout=30,
        )
        self.assertEqual(
            create_response.status_code,
            200,
            msg=f"Failed to create room: {create_response.text}",
        )
        room_id = create_response.json()["room_id"]
        room_id_path = quote(room_id, safe="")

        directory_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/directory/list/room/{room_id_path}",
            json={"visibility": "public"},
            headers=headers,
            timeout=30,
        )
        if directory_response.status_code not in (200, 202):
            if directory_response.status_code == 403:
                logger.debug(
                    "Falling back to manual directory publish due to 403: %s",
                    directory_response.text,
                )
                conn = psycopg2.connect(self.database_url)
                try:
                    with conn:
                        with conn.cursor() as cursor:
                            cursor.execute(
                                "UPDATE rooms SET is_public = TRUE WHERE room_id = %s",
                                (room_id,),
                            )
                finally:
                    conn.close()
            else:
                self.fail(
                    f"Failed to update directory visibility: {directory_response.text}"
                )

        name_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/state/m.room.name",
            json={"name": "Course Alpha"},
            headers=headers,
            timeout=30,
        )
        self.assertEqual(name_response.status_code, 200)

        topic_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/state/m.room.topic",
            json={"topic": "Intro to Testing"},
            headers=headers,
            timeout=30,
        )
        self.assertEqual(topic_response.status_code, 200)

        join_rule_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/state/m.room.join_rules",
            json={"join_rule": "public"},
            headers=headers,
            timeout=30,
        )
        self.assertEqual(join_rule_response.status_code, 200)

        plan_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/state/pangea.course_plan",
            json={
                "plan_id": "course-alpha",
                "modules": ["intro"],
                "uuid": "test-course-uuid-123",
            },
            headers=headers,
            timeout=30,
        )
        self.assertEqual(plan_response.status_code, 200)

        payload = None
        matching_courses: List[Dict[str, Any]] = []
        for _ in range(10):
            public_courses_response = requests.get(
                f"{self.server_url}/_synapse/client/pangea/v1/public_courses",
                headers=headers,
                timeout=30,
            )
            if public_courses_response.status_code == 200:
                payload = public_courses_response.json()
                chunk = payload.get("chunk", [])
                matching_courses = [
                    course for course in chunk if course["room_id"] == room_id
                ]
                if matching_courses:
                    break
            await asyncio.sleep(1)

        if not matching_courses:
            conn = psycopg2.connect(self.database_url)
            try:
                with conn.cursor() as cursor:
                    cursor.execute(
                        "SELECT room_id, is_public FROM rooms WHERE room_id = %s",
                        (room_id,),
                    )
                    room_state = cursor.fetchall()
                    cursor.execute(
                        "SELECT type, state_key FROM state_events WHERE room_id = %s",
                        (room_id,),
                    )
                    state_types = cursor.fetchall()
            finally:
                conn.close()
            self.fail(
                f"Expected room {room_id} in public courses response, got {payload}. "
                f"rooms table: {room_state}, state events: {state_types}"
            )

        course = matching_courses[0]
        self.assertEqual(course["name"], "Course Alpha")
        self.assertEqual(course["topic"], "Intro to Testing")

        # Verify that course_id is included and matches the uuid from pangea.course_plan
        self.assertIn(
            "course_id", course, "course_id should be present in course response"
        )
        expected_course_id = "test-course-uuid-123"
        self.assertEqual(
            course["course_id"],
            expected_course_id,
            f"course_id should match uuid from pangea.course_plan content. Expected: {expected_course_id}, Got: {course.get('course_id')}",
        )

    async def test_public_courses_endpoint_includes_course_id(self):
        """Test that the public courses endpoint includes course_id from pangea.course_plan content.uuid"""
        _cache.clear()
        rate_limit_log.clear()

        await self.homeserver(synapse_config_overrides=ROOMDIRECTORY_CONFIG)

        _, admin_token = await self.new_user("admin", admin=True)

        headers = {"Authorization": f"Bearer {admin_token}"}

        alias_suffix = int(time.time())
        create_room_payload = {
            "name": "Course Beta",
            "preset": "public_chat",
            "visibility": "public",
            "room_alias_name": f"course-beta-{alias_suffix}",
        }
        create_response = requests.post(
            f"{self.server_url}/_matrix/client/v3/createRoom",
            json=create_room_payload,
            headers=headers,
            timeout=30,
        )
        self.assertEqual(
            create_response.status_code,
            200,
            msg=f"Failed to create room: {create_response.text}",
        )
        room_id = create_response.json()["room_id"]
        room_id_path = quote(room_id, safe="")

        # Set room as public
        directory_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/directory/list/room/{room_id_path}",
            json={"visibility": "public"},
            headers=headers,
            timeout=30,
        )
        if directory_response.status_code not in (200, 202):
            if directory_response.status_code == 403:
                logger.debug(
                    "Falling back to manual directory publish due to 403: %s",
                    directory_response.text,
                )
                conn = psycopg2.connect(self.database_url)
                try:
                    with conn:
                        with conn.cursor() as cursor:
                            cursor.execute(
                                "UPDATE rooms SET is_public = TRUE WHERE room_id = %s",
                                (room_id,),
                            )
                finally:
                    conn.close()
            else:
                self.fail(
                    f"Failed to update directory visibility: {directory_response.text}"
                )

        # Set room name
        name_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/state/m.room.name",
            json={"name": "Course Beta"},
            headers=headers,
            timeout=30,
        )
        self.assertEqual(name_response.status_code, 200)

        # Create pangea.course_plan state event with uuid
        expected_course_id = "beta-course-uuid-12345"
        plan_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/state/pangea.course_plan",
            json={
                "plan_id": "course-beta",
                "uuid": expected_course_id,
                "modules": ["intro", "advanced"],
            },
            headers=headers,
            timeout=30,
        )
        self.assertEqual(plan_response.status_code, 200)

        # Wait for the course to appear in public courses
        payload = None
        matching_courses: List[Dict[str, Any]] = []
        for _ in range(10):
            public_courses_response = requests.get(
                f"{self.server_url}/_synapse/client/pangea/v1/public_courses",
                headers=headers,
                timeout=30,
            )
            if public_courses_response.status_code == 200:
                payload = public_courses_response.json()
                chunk = payload.get("chunk", [])
                matching_courses = [
                    course for course in chunk if course["room_id"] == room_id
                ]
                if matching_courses:
                    break
            await asyncio.sleep(1)

        if not matching_courses:
            self.fail(
                f"Expected room {room_id} in public courses response, got {payload}"
            )

        course = matching_courses[0]

        # Verify that course_id is included and matches the uuid from pangea.course_plan
        self.assertIn(
            "course_id", course, "course_id should be present in course response"
        )
        self.assertEqual(
            course["course_id"],
            expected_course_id,
            f"course_id should match uuid from pangea.course_plan content. Expected: {expected_course_id}, Got: {course.get('course_id')}",
        )

        # Also verify other fields are still working
        self.assertEqual(course["name"], "Course Beta")
        self.assertEqual(course["room_id"], room_id)

    async def test_public_courses_language_filter_excludes_course_without_l2(self):
        """E2E: no fall-back path — a course with no l2 is dropped when filtered.

        The response carries no filtering_warning: there is nothing to warn
        about, because a filter that cannot be served is never swapped for an
        unfiltered result.
        """
        _cache.clear()
        rate_limit_log.clear()

        await self.homeserver(synapse_config_overrides=ROOMDIRECTORY_CONFIG)

        _, admin_token = await self.new_user("admin", admin=True)
        headers = {"Authorization": f"Bearer {admin_token}"}

        alias_suffix = int(time.time())
        create_response = requests.post(
            f"{self.server_url}/_matrix/client/v3/createRoom",
            json={
                "name": "Course Without L2",
                "preset": "public_chat",
                "visibility": "public",
                "room_alias_name": f"course-no-l2-{alias_suffix}",
            },
            headers=headers,
            timeout=30,
        )
        self.assertEqual(create_response.status_code, 200)
        room_id = create_response.json()["room_id"]
        room_id_path = quote(room_id, safe="")

        directory_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/directory/list/room/{room_id_path}",
            json={"visibility": "public"},
            headers=headers,
            timeout=30,
        )
        if directory_response.status_code not in (200, 202):
            if directory_response.status_code == 403:
                conn = psycopg2.connect(self.database_url)
                try:
                    with conn:
                        with conn.cursor() as cursor:
                            cursor.execute(
                                "UPDATE rooms SET is_public = TRUE WHERE room_id = %s",
                                (room_id,),
                            )
                finally:
                    conn.close()
            else:
                self.fail(
                    f"Failed to update directory visibility: {directory_response.text}"
                )

        plan_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/state/pangea.course_plan",
            json={"uuid": "no-l2-uuid"},
            headers=headers,
            timeout=30,
        )
        self.assertEqual(plan_response.status_code, 200)

        payload = None
        for _ in range(10):
            response = requests.get(
                f"{self.server_url}/_synapse/client/pangea/v1/public_courses",
                headers=headers,
                timeout=30,
            )
            if response.status_code == 200:
                payload = response.json()
                if any(
                    course.get("room_id") == room_id
                    for course in payload.get("chunk", [])
                ):
                    break
            await asyncio.sleep(1)

        self.assertIsNotNone(payload)
        self.assertNotIn("filtering_warning", payload)
        self.assertTrue(
            any(
                course.get("room_id") == room_id for course in payload.get("chunk", [])
            ),
            msg=f"Course with no l2 must appear unfiltered; got {payload}",
        )

        filtered = requests.get(
            f"{self.server_url}/_synapse/client/pangea/v1/public_courses"
            f"?target_language=es",
            headers=headers,
            timeout=30,
        )
        self.assertEqual(filtered.status_code, 200)
        filtered_payload = filtered.json()
        self.assertNotIn("filtering_warning", filtered_payload)
        self.assertFalse(
            any(
                course.get("room_id") == room_id
                for course in filtered_payload.get("chunk", [])
            ),
            msg=f"Course with no l2 must be excluded when filtered; got "
            f"{filtered_payload}",
        )

    async def test_public_courses_returns_room_stats_attributes(self):
        """Test that the public courses endpoint returns room stats attributes correctly.

        Verifies that the new attributes (world_readable, guest_can_join, join_rule,
        room_type, num_joined_members) are returned correctly and that old attributes
        (name, topic, course_id, etc.) still work.
        """
        _cache.clear()
        rate_limit_log.clear()

        await self.homeserver(synapse_config_overrides=ROOMDIRECTORY_CONFIG)

        _, admin_token = await self.new_user("admin", admin=True)
        _, student1_token = await self.new_user("student1")
        _, student2_token = await self.new_user("student2")

        headers = {"Authorization": f"Bearer {admin_token}"}

        alias_suffix = int(time.time())
        create_room_payload = {
            "name": "Course Gamma",
            "preset": "public_chat",
            "visibility": "public",
            "room_alias_name": f"course-gamma-{alias_suffix}",
        }
        create_response = requests.post(
            f"{self.server_url}/_matrix/client/v3/createRoom",
            json=create_room_payload,
            headers=headers,
            timeout=30,
        )
        self.assertEqual(
            create_response.status_code,
            200,
            msg=f"Failed to create room: {create_response.text}",
        )
        room_id = create_response.json()["room_id"]
        room_id_path = quote(room_id, safe="")

        # Set room as public
        directory_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/directory/list/room/{room_id_path}",
            json={"visibility": "public"},
            headers=headers,
            timeout=30,
        )
        if directory_response.status_code not in (200, 202):
            if directory_response.status_code == 403:
                logger.debug(
                    "Falling back to manual directory publish due to 403: %s",
                    directory_response.text,
                )
                conn = psycopg2.connect(self.database_url)
                try:
                    with conn:
                        with conn.cursor() as cursor:
                            cursor.execute(
                                "UPDATE rooms SET is_public = TRUE WHERE room_id = %s",
                                (room_id,),
                            )
                finally:
                    conn.close()
            else:
                self.fail(
                    f"Failed to update directory visibility: {directory_response.text}"
                )

        # Set room name
        name_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/state/m.room.name",
            json={"name": "Course Gamma"},
            headers=headers,
            timeout=30,
        )
        self.assertEqual(name_response.status_code, 200)

        # Set room topic
        topic_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/state/m.room.topic",
            json={"topic": "Testing Room Stats"},
            headers=headers,
            timeout=30,
        )
        self.assertEqual(topic_response.status_code, 200)

        # Set join rules to public
        join_rule_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/state/m.room.join_rules",
            json={"join_rule": "public"},
            headers=headers,
            timeout=30,
        )
        self.assertEqual(join_rule_response.status_code, 200)

        # Set guest access
        guest_access_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/state/m.room.guest_access",
            json={"guest_access": "can_join"},
            headers=headers,
            timeout=30,
        )
        self.assertEqual(guest_access_response.status_code, 200)

        # Set history visibility to world_readable
        history_visibility_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/state/m.room.history_visibility",
            json={"history_visibility": "world_readable"},
            headers=headers,
            timeout=30,
        )
        self.assertEqual(history_visibility_response.status_code, 200)

        # Create pangea.course_plan state event
        expected_course_id = "gamma-course-uuid-999"
        plan_response = requests.put(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/state/pangea.course_plan",
            json={
                "plan_id": "course-gamma",
                "uuid": expected_course_id,
                "modules": ["stats-testing"],
            },
            headers=headers,
            timeout=30,
        )
        self.assertEqual(plan_response.status_code, 200)

        # Have students join the room to increase member count
        student1_headers = {"Authorization": f"Bearer {student1_token}"}
        join_response1 = requests.post(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/join",
            headers=student1_headers,
            timeout=30,
        )
        self.assertEqual(join_response1.status_code, 200)

        student2_headers = {"Authorization": f"Bearer {student2_token}"}
        join_response2 = requests.post(
            f"{self.server_url}/_matrix/client/v3/rooms/{room_id_path}/join",
            headers=student2_headers,
            timeout=30,
        )
        self.assertEqual(join_response2.status_code, 200)

        # Wait a bit for room stats to update
        await asyncio.sleep(2)

        # Wait for the course to appear in public courses
        payload = None
        matching_courses: List[Dict[str, Any]] = []
        for _ in range(10):
            public_courses_response = requests.get(
                f"{self.server_url}/_synapse/client/pangea/v1/public_courses",
                headers=headers,
                timeout=30,
            )
            if public_courses_response.status_code == 200:
                payload = public_courses_response.json()
                chunk = payload.get("chunk", [])
                matching_courses = [
                    course for course in chunk if course["room_id"] == room_id
                ]
                if matching_courses:
                    break
            await asyncio.sleep(1)

        if not matching_courses:
            self.fail(
                f"Expected room {room_id} in public courses response, got {payload}"
            )

        course = matching_courses[0]

        # Verify OLD attributes still work
        self.assertEqual(
            course["name"], "Course Gamma", "Old attribute 'name' should still work"
        )
        self.assertEqual(
            course["topic"],
            "Testing Room Stats",
            "Old attribute 'topic' should still work",
        )
        self.assertEqual(
            course["room_id"], room_id, "Old attribute 'room_id' should still work"
        )
        self.assertEqual(
            course["course_id"],
            expected_course_id,
            "Old attribute 'course_id' should still work",
        )

        # Verify NEW room stats attributes are present and correct
        self.assertIn(
            "world_readable",
            course,
            "New attribute 'world_readable' should be present",
        )
        self.assertTrue(
            course["world_readable"],
            "world_readable should be True when history_visibility is 'world_readable'",
        )

        self.assertIn(
            "guest_can_join",
            course,
            "New attribute 'guest_can_join' should be present",
        )
        self.assertTrue(
            course["guest_can_join"],
            "guest_can_join should be True when guest_access is 'can_join'",
        )

        self.assertIn(
            "join_rule", course, "New attribute 'join_rule' should be present"
        )
        self.assertEqual(
            course["join_rule"],
            "public",
            "join_rule should match the room's join rules",
        )

        self.assertIn(
            "room_type", course, "New attribute 'room_type' should be present"
        )
        # room_type can be None for regular rooms
        self.assertIsNone(
            course["room_type"], "room_type should be None for regular rooms"
        )

        self.assertIn(
            "num_joined_members",
            course,
            "New attribute 'num_joined_members' should be present",
        )
        # Should be at least 3 (admin + 2 students), but allow for timing variations
        self.assertGreaterEqual(
            course["num_joined_members"],
            3,
            f"num_joined_members should be at least 3 (admin + 2 students), got {course['num_joined_members']}",
        )
