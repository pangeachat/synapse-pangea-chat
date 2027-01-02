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
#: On the bot's reply that told the team: the record of when they were told.
ESCALATED_KEY = "chat.pangea.support_escalated"
#: On the bot's message that it reached its daily limit. Read only here, so that
#: it is posted once a day.
LIMIT_KEY = "chat.pangea.support_limit"
#: On the message that says the bot reads nothing more that day: the team was told.
#: Read only here.
STOPPED_KEY = "chat.pangea.support_stopped"
#: On a reply that suggests a next step, its name, so that none is suggested for a
#: day and this one is not suggested again, and
#: on one that states facts from the user's account, so that the handler can
#: leave it out of what it saves. Read only here.
SUGGESTED_KEY = "chat.pangea.support_suggested_step"
ACCOUNT_KEY = "chat.pangea.support_account_answer"
#: On a reply that thanked the user for feedback, so that the bot does it once in a
#: chat. Read only here.
THANKED_KEY = "chat.pangea.support_thanked"
#: On a reply to a request for a person, so that the handler does not alert the team
#: again each time the user asks while it is awaited. Read only here.
ASKED_KEY = "chat.pangea.support_asked_for_person"
#: On an answer with a button: the screen's name and the app path it opens.
SCREEN_KEY = "chat.pangea.support_screen"
DESTINATION_KEY = "pangea.destination.path"
#: For a button to a page of the teacher dashboard. A key of its own, because an
#: installed app follows the one above as its own route.
DASHBOARD_KEY = "pangea.destination.dashboard_path"
