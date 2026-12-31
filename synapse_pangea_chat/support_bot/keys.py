"""The event content keys of a support chat (pangeachat/.github#1197, "Shared
contract"). Other repos read and write them: a rename is a cross-repo change."""

#: On a user's message: the details of a report sent from a screen.
REPORT_KEY = "chat.pangea.support_report"
#: On a user's message: ``true`` when they pressed the ask-for-a-person control.
REQUEST_PERSON_KEY = "chat.pangea.support_request_person"

#: On every message the bot posts. A message from the Support account without
#: it was written by a person.
SUPPORT_BOT_KEY = "chat.pangea.support_bot"
#: On the bot's reply: the id of the user's message it answers. Read only here,
#: to answer that message again. The last one before the reply may be another:
#: the user can write while an answer is being made.
ANSWERS_KEY = "chat.pangea.support_answers"
#: On the bot's reply once the team was told. This is the record the quiet
#: rule reads (``quiet.py``).
ESCALATED_KEY = "chat.pangea.support_escalated"
#: On an answer with a button: the screen's name and the app path it opens.
SCREEN_KEY = "chat.pangea.support_screen"
DESTINATION_KEY = "pangea.destination.path"
