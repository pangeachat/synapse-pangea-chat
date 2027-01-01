"""Whether an account is a verified educator (pangeachat/.github#799,
educators doc "Only when verified"), the one gate on making a course
Protected.

The CMS keeps the record (contacts doc, ``verified``): Synapse sends the
email addresses it has confirmed on the account, read live, and the CMS
answers whether a contact verified at any of them. It is asked with the
module's own CMS key, as the contact refusal is, and never cached. A check
that cannot be made is not a yes: an unconfigured or unreachable CMS, or an
answer of the wrong shape, raises ``VerificationUnavailable``.
"""

from __future__ import annotations

import json
from typing import Any, List

from synapse.module_api import ModuleApi

from synapse_pangea_chat.cms_http import cms_request, service_headers
from synapse_pangea_chat.config import PangeaChatConfig
from synapse_pangea_chat.notice_delivery.contact_refusal import confirmed_addresses

# The CMS answers 400 past 20 addresses; an account with more is asked in turns.
MAX_ADDRESSES_PER_ASK = 20
TIMEOUT_SECONDS = 10


class VerificationUnavailable(Exception):
    """Whether the account is a verified educator could not be read."""


class VerifiedEducators:
    def __init__(
        self,
        api: ModuleApi,
        config: PangeaChatConfig,
        *,
        timeout_seconds: int = TIMEOUT_SECONDS,
    ):
        self._timeout_seconds = timeout_seconds
        self._http = api.http_client
        self._reactor = api._hs.get_reactor()
        self._store = api._hs.get_datastores().main
        base = config.cms_base_url.rstrip("/")
        key = config.cms_service_api_key
        self._configured = bool(base and key)
        self._url = base + "/api/contacts/verified"
        self._headers = service_headers(key, json_body=True)

    async def is_verified(self, user_id: str) -> bool:
        addresses = await confirmed_addresses(self._store, user_id)
        if not addresses:
            # No confirmed address: no contact can vouch for the account.
            return False
        if not self._configured:
            raise VerificationUnavailable("the CMS is not configured")
        for start in range(0, len(addresses), MAX_ADDRESSES_PER_ASK):
            if await self._ask(addresses[start : start + MAX_ADDRESSES_PER_ASK]):
                return True
        return False

    async def _ask(self, addresses: List[str]) -> bool:
        try:
            code, raw = await cms_request(
                self._http,
                "POST",
                self._url,
                self._headers,
                max_bytes=4_096,
                body={"emails": addresses},
                timeout_seconds=self._timeout_seconds,
                reactor=self._reactor,
            )
        except Exception as error:  # noqa: BLE001
            raise VerificationUnavailable(
                f"CMS unreachable: {type(error).__name__}"
            ) from error
        if code != 200:
            raise VerificationUnavailable(f"CMS answered {code}")
        try:
            payload: Any = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as error:
            raise VerificationUnavailable("CMS answered non-JSON") from error
        if not isinstance(payload, dict) or not isinstance(
            payload.get("verified"), bool
        ):
            raise VerificationUnavailable("CMS answer is not the contract's shape")
        return payload["verified"]
