"""What the homeserver knows about the user who wrote to Support, so that the
answer fits them: ``about_user`` in the request to the handler.

Each fact is read when the message is answered, and nothing is stored: all but
one are reads of this server's own database. A fact that cannot be read is left
out, which the handler takes as unknown, and the user still gets an answer.
"""

from __future__ import annotations

import re
from typing import Any, Awaitable, Callable, Dict, List, Mapping, TypeGuard

from synapse.api.constants import EventTypes, Membership
from synapse.module_api import ModuleApi

from synapse_pangea_chat.analytics_forward.consent import (
    ANALYTICS_ROOM_TYPE,
    COURSE_ADMIN_POWER_LEVEL,
    COURSE_PLAN_TYPE,
    COURSE_ROOM_TYPE,
    PROFILE_KEY,
    primary_subtag,
)
from synapse_pangea_chat.config import PangeaChatConfig
from synapse_pangea_chat.moderation.compat import reraise_if_cancelled
from synapse_pangea_chat.moderation.courses import is_course, power_level
from synapse_pangea_chat.student_invitations.verified_educators import VerifiedEducators

#: The CMS lookup is the one read that leaves this server, and a user is waiting.
VERIFIED_TIMEOUT_SECONDS = 2

MAX_COURSES = 20
_MAX_NAME = 100
_MAX_NAMES = 100

_PROFILE_TYPE = "profile"
_JOURNEY_TYPE = "pangea.journey_checklist"
_SAVED_SESSIONS_TYPE = "pangea.activity_room_ids"
#: The app id of every mobile build's push registration.
_MOBILE_APP_ID = "com.talktolearn.chat"

_TIP_PREFIX = "InstructionsEnum."
#: Account data is the user's own to write, so only what looks like the app's
#: own names and codes is passed on.
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,59}")
_CODE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,19}")

#: Called with the part that could not be read and why.
Unread = Callable[[str, BaseException], None]


class AboutUser:
    def __init__(self, api: ModuleApi, config: PangeaChatConfig) -> None:
        self._api = api
        self._main: Any = api._hs.get_datastores().main
        self._verified = VerifiedEducators(
            api, config, timeout_seconds=VERIFIED_TIMEOUT_SECONDS
        )

    async def read(self, user_id: str, unread: Unread) -> Dict[str, Any]:
        facts: Dict[str, Any] = {}
        parts: Dict[str, Callable[[str], Awaitable[Dict[str, Any]]]] = {
            "profile": self._profile,
            "journey": self._journey,
            "courses": self._courses,
            "saved_sessions": self._saved_sessions,
            "level_reached": self._level_reached,
            "mobile_app": self._mobile_app,
            "verified_educator": self._verified_educator,
        }
        for part, read in parts.items():
            try:
                facts.update(await read(user_id))
            except Exception as e:
                reraise_if_cancelled(e)
                unread(part, e)
        return facts

    async def _profile(self, user_id: str) -> Dict[str, Any]:
        profile = await self._account_data(user_id, _PROFILE_TYPE)
        settings = _mapping(profile.get("user_settings"))
        facts: Dict[str, Any] = {}
        role = settings.get("self_identified_role")
        if role in ("student", "teacher"):
            facts["says_role"] = role
        for fact, key in (
            ("base_language", "source_language"),
            ("target_language", "target_language"),
            ("level_setting", "user_cefr"),
        ):
            value = settings.get(key)
            if isinstance(value, str) and _CODE.fullmatch(value):
                facts[fact] = value
        tips = profile.get("instructions_settings")
        if isinstance(tips, Mapping):
            facts["tips_closed"] = _names(
                key[len(_TIP_PREFIX) :]
                for key, closed in tips.items()
                if closed is True and key.startswith(_TIP_PREFIX)
            )
        return facts

    async def _journey(self, user_id: str) -> Dict[str, Any]:
        journey = await self._account_data(user_id, _JOURNEY_TYPE)
        # An app too old to keep this record has written none: unknown, not none.
        if not journey:
            return {}
        prompts = _mapping(journey.get("prompts"))
        return {
            "first_time_steps": _names(
                step
                for step, at in _mapping(journey.get("steps")).items()
                if _is_int(at)
            ),
            "prompts": {
                name: {
                    "dismissed": (
                        prompts[name]["dismissCount"]
                        if _is_int(prompts[name].get("dismissCount"))
                        else 0
                    ),
                    "accepted": _is_int(prompts[name].get("acceptedAt"))
                    or _is_int(prompts[name].get("completedAt")),
                }
                for name in _names(
                    k for k, v in prompts.items() if isinstance(v, Mapping)
                )
            },
        }

    async def _courses(self, user_id: str) -> Dict[str, Any]:
        courses: List[Dict[str, str]] = []
        for room_id in await self._joined(user_id, COURSE_ROOM_TYPE):
            state = await self._api.get_room_state(
                room_id,
                [
                    (EventTypes.Create, ""),
                    (EventTypes.PowerLevels, ""),
                    (EventTypes.Name, ""),
                    (COURSE_PLAN_TYPE, ""),
                ],
            )
            if not is_course(state):
                continue
            named = state.get((EventTypes.Name, ""))
            name = named.content.get("name") if named is not None else None
            admin = power_level(state, user_id) >= COURSE_ADMIN_POWER_LEVEL
            courses.append(
                {
                    "name": name[:_MAX_NAME] if isinstance(name, str) else "",
                    "role": "admin" if admin else "member",
                }
            )
        # The ones they run first, when there are more than can be sent.
        courses.sort(key=lambda course: (course["role"], course["name"]))
        return {"courses": courses[:MAX_COURSES]}

    async def _saved_sessions(self, user_id: str) -> Dict[str, Any]:
        """Per language, the length of the list the app keeps: the sessions and
        discussions they saved."""
        saved: Dict[str, set] = {}
        for room_id in await self._joined(user_id, ANALYTICS_ROOM_TYPE):
            state = await self._api.get_room_state(
                room_id, [(EventTypes.Create, ""), (_SAVED_SESSIONS_TYPE, "")]
            )
            create = state.get((EventTypes.Create, ""))
            # A teacher is in their students' rooms too.
            if create is None or create.sender != user_id:
                continue
            language = create.content.get("lang_code") or create.content.get("langCode")
            if not isinstance(language, str) or not _CODE.fullmatch(language):
                continue
            listed = state.get((_SAVED_SESSIONS_TYPE, ""))
            ids = listed.content.get("room_ids") if listed is not None else None
            # The app can have made two rooms for one language.
            saved.setdefault(primary_subtag(language), set()).update(
                i
                for i in (ids if isinstance(ids, (list, tuple)) else ())
                if isinstance(i, str)
            )
        return {"saved_sessions": {code: len(ids) for code, ids in saved.items()}}

    async def _level_reached(self, user_id: str) -> Dict[str, Any]:
        profiles = await self._main.get_profile_data_for_users([user_id])
        analytics = _mapping(
            _mapping(_mapping(profiles.get(user_id)).get(PROFILE_KEY)).get("analytics")
        )
        levels: Dict[str, int] = {}
        for language, entry in analytics.items():
            level = _mapping(entry).get("level")
            if _is_int(level) and _CODE.fullmatch(language):
                # Old profiles have an entry per regional variant.
                code = primary_subtag(language)
                levels[code] = max(level, levels.get(code, 0))
        return {"level_reached": levels}

    async def _mobile_app(self, user_id: str) -> Dict[str, Any]:
        for pusher in await self._main.get_pushers_by_user_id(user_id):
            if pusher.kind == "http" and pusher.app_id.startswith(_MOBILE_APP_ID):
                return {"has_mobile_app": True}
        # They may have the app without notifications: unknown, not no.
        return {}

    async def _verified_educator(self, user_id: str) -> Dict[str, Any]:
        return {"verified_educator": await self._verified.is_verified(user_id)}

    async def _account_data(self, user_id: str, data_type: str) -> Mapping[str, Any]:
        return _mapping(
            await self._api.account_data_manager.get_global(user_id, data_type)
        )

    async def _joined(self, user_id: str, room_type: str) -> List[str]:
        rooms = await self._main.get_rooms_for_local_user_where_membership_is(
            user_id, (Membership.JOIN,)
        )
        types = await self._main.bulk_get_room_type({room.room_id for room in rooms})
        return sorted(room_id for room_id, kind in types.items() if kind == room_type)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _names(names: Any) -> List[str]:
    return sorted(name for name in names if _NAME.fullmatch(name))[:_MAX_NAMES]
