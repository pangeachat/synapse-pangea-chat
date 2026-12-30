"""The one rate limiter the endpoints share."""

import pathlib
import re
import unittest
from unittest.mock import patch

from synapse_pangea_chat import rate_limit
from synapse_pangea_chat.config import PangeaChatConfig
from synapse_pangea_chat.rate_limit import (
    SlidingWindowRateLimiter,
    forget_requests,
    is_rate_limited,
)

PACKAGE = pathlib.Path(rate_limit.__file__).parent


def at(now: float):
    return patch.object(rate_limit.time, "time", return_value=now)


class TestSharedRateLimit(unittest.TestCase):
    def setUp(self) -> None:
        forget_requests()
        self.addCleanup(forget_requests)

    def test_every_endpoint_named_in_the_code_has_both_options(self):
        config = PangeaChatConfig()
        named = {
            endpoint
            for path in PACKAGE.rglob("*.py")
            for endpoint in re.findall(
                r'\bis_rate_limited\(\s*"(\w+)"', path.read_text()
            )
        }
        self.assertGreaterEqual(len(named), 12)
        for endpoint in named:
            with self.subTest(endpoint=endpoint):
                self.assertFalse(is_rate_limited(endpoint, "@a:home", config))

    def test_endpoints_do_not_share_a_budget(self):
        config = PangeaChatConfig(
            delete_room_requests_per_burst=1, delete_user_requests_per_burst=1
        )
        with at(1000.0):
            self.assertFalse(is_rate_limited("delete_room", "@a:home", config))
            self.assertTrue(is_rate_limited("delete_room", "@a:home", config))
            self.assertFalse(is_rate_limited("delete_user", "@a:home", config))

    def test_a_refused_request_does_not_extend_the_wait(self):
        config = PangeaChatConfig(
            delete_room_requests_per_burst=1, delete_room_burst_duration_seconds=60
        )
        with at(1000.0):
            self.assertFalse(is_rate_limited("delete_room", "@a:home", config))
        with at(1059.0):
            self.assertTrue(is_rate_limited("delete_room", "@a:home", config))
        with at(1061.0):
            self.assertFalse(is_rate_limited("delete_room", "@a:home", config))

    def test_a_quiet_caller_is_forgotten(self):
        limiter = SlidingWindowRateLimiter(
            requests_per_burst=5, burst_duration_seconds=60
        )
        with at(1000.0):
            for n in range(50):
                limiter.is_rate_limited(f"@user{n}:home")
        with at(1061.0):
            limiter.is_rate_limited("@late:home")
        self.assertEqual(list(limiter._log), ["@late:home"])


if __name__ == "__main__":
    unittest.main()
