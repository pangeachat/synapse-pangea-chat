"""Removing an account's email pushers, which send Synapse's missed-message mail."""

from __future__ import annotations

from typing import Optional

from synapse.module_api import ModuleApi

EMAIL_PUSHER_APP_ID = "m.email"


async def remove_email_pushers(
    api: ModuleApi, user_id: str, *, address: Optional[str] = None
) -> int:
    """Remove the account's email pushers and return how many there were.

    With ``address``, only the pushers that mail it, whatever casing they were
    created with. The account's own email addresses are never touched.
    """
    hs = api._hs
    pusher_pool = hs.get_pusherpool()
    removed = 0
    for pusher in await hs.get_datastores().main.get_pushers_by_user_id(user_id):
        if pusher.app_id != EMAIL_PUSHER_APP_ID:
            continue
        if address is not None and pusher.pushkey.lower() != address.lower():
            continue
        await pusher_pool.remove_pusher(pusher.app_id, pusher.pushkey, user_id)
        removed += 1
    # What Synapse's own unsubscribe does after removing a pusher, so the
    # pusher worker stops it too.
    hs.get_notifier().on_new_replication_data()
    return removed
