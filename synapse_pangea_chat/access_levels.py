"""Access levels: which accounts may call a privileged endpoint.

An endpoint names the level it needs. Config ``access_levels`` lists, per
level, the full Matrix user IDs that hold it, so a service account is given
the endpoints its job needs and nothing else. A server admin holds every
level. Design: .github/instructions/access-levels.instructions.md.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, Mapping, Tuple

from synapse.module_api import ModuleApi

if TYPE_CHECKING:
    from synapse_pangea_chat.config import PangeaChatConfig

# The reads and the one write the CMS makes: activity_usage, quest_courses,
# find_user_by_email and remove_email_pusher.
CONTENT = "content"

LEVELS = (CONTENT,)


def parse_access_levels(raw: Any) -> Dict[str, Tuple[str, ...]]:
    """The ``access_levels`` config value, checked. A misspelled level or a
    malformed user ID stops the server at startup: read leniently, either
    would quietly leave an account without the access it was meant to have."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("access_levels must map a level to a list of user IDs")
    parsed: Dict[str, Tuple[str, ...]] = {}
    for level, user_ids in raw.items():
        if level not in LEVELS:
            raise ValueError(
                f"access_levels: unknown level {level!r}; known: {', '.join(LEVELS)}"
            )
        if not isinstance(user_ids, list) or not all(
            isinstance(u, str) and u.startswith("@") and ":" in u for u in user_ids
        ):
            raise ValueError(
                f"access_levels.{level} must be a list of full Matrix user IDs"
            )
        parsed[level] = tuple(user_ids)
    return parsed


async def holds_level(
    api: ModuleApi, config: "PangeaChatConfig", user_id: str, level: str
) -> bool:
    """Whether ``user_id`` may call an endpoint that needs ``level``."""
    if user_id in config.access_levels.get(level, ()):
        return True
    return await api.is_user_admin(user_id)
