"""Whether a failed send was the recipient's address being refused.

Twisted raises ``SMTPDeliveryError`` with the server's last reply as its
``code`` for several different refusals: every recipient refused ("No
recipients accepted"), the message refused after DATA with the recipient
accepted, and the sender refused at MAIL FROM with no recipient asked. Only
the first is about the address; the other two fail every send the same way.
So the per-recipient replies in ``addresses`` decide, not the top-level code.
"""

from __future__ import annotations

from twisted.mail.smtp import SMTPDeliveryError


def recipient_refused(error: BaseException) -> bool:
    """True only when the mail server refused every recipient for good (a 5xx
    reply to each RCPT): the address is the caller's to correct."""
    if not isinstance(error, SMTPDeliveryError):
        return False
    answers = error.addresses or ()
    return bool(answers) and all(500 <= code < 600 for _, code, _ in answers)
