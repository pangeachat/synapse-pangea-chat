"""Notice delivery: push-or-email delivery of bot notices, the learner's
communication preferences, the logged-out unsubscribe surface, and the
first-party click record.

Design: the engagement repo's notices doc and engagement-decisions docs;
contracts: instructions/notice-delivery.instructions.md.
"""

from synapse_pangea_chat.notice_delivery.click import NoticeClick
from synapse_pangea_chat.notice_delivery.contact_preferences import ContactPreferences
from synapse_pangea_chat.notice_delivery.deliver import DeliverNotice
from synapse_pangea_chat.notice_delivery.missed_message_unsubscribe import (
    MISSED_MESSAGE_UNSUBSCRIBE_PATH,
    MissedMessageUnsubscribe,
)
from synapse_pangea_chat.notice_delivery.open_session_notice import OpenSessionNotice
from synapse_pangea_chat.notice_delivery.prepare import PrepareNotice
from synapse_pangea_chat.notice_delivery.reconcile import ReconcileNotices
from synapse_pangea_chat.notice_delivery.refusal_store import RefusalStore
from synapse_pangea_chat.notice_delivery.unsubscribe import NoticeUnsubscribe
from synapse_pangea_chat.notice_delivery.unsubscribe_link import MintUnsubscribeLink

__all__ = [
    "ContactPreferences",
    "DeliverNotice",
    "MISSED_MESSAGE_UNSUBSCRIBE_PATH",
    "MissedMessageUnsubscribe",
    "NoticeClick",
    "NoticeUnsubscribe",
    "MintUnsubscribeLink",
    "OpenSessionNotice",
    "PrepareNotice",
    "ReconcileNotices",
    "RefusalStore",
]
