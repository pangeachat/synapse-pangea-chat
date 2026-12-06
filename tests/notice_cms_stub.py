"""Notice delivery and the course invitation email ask whether the person
refused the kind of mail: the CMS contact (``notice_delivery/contact_refusal.py``)
and, for an invitation, the account that has the address confirmed. Tests
about other behaviour use this stand-in person who refuses nothing; a test
about refusals patches its own."""

from unittest import mock

NOTHING_REFUSED = (200, b'{"refused": false, "suppressed": false}')
_patchers = [
    mock.patch(
        "synapse_pangea_chat.notice_delivery.contact_refusal.cms_request",
        new=mock.AsyncMock(return_value=NOTHING_REFUSED),
    ),
    mock.patch(
        "synapse_pangea_chat.email_invite.course_invitation_api."
        "CourseInvitationAPI._account_refused",
        new=mock.AsyncMock(return_value=False),
    ),
]


def start() -> None:
    for patcher in _patchers:
        patcher.start()


def stop() -> None:
    for patcher in _patchers:
        patcher.stop()
