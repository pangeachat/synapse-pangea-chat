---
applyTo: "synapse_pangea_chat/support_bot/**,tests/*support_bot*"
description: "The homeserver's part of the support bot: which messages it answers as Support, when it stays out of the chat, and what the user sees when no answer comes."
---

# Support Bot: the Homeserver's Part

**Intended — not yet implemented.**

The homeserver notices when a user writes in their support chat, asks the choreographer for an answer, and posts it there as the Support account. It exists so the user gets an answer in seconds, in the same chat a person answers in. What support is, what the bot says and when it escalates are in the org [support doc](../../../.github/.github/instructions/support.instructions.md). Reports sent from a screen are in [report an issue](../../../.github/.github/instructions/report-an-issue.instructions.md).

## What the user experiences

1. The user opens the support chat, which invites Support. Support joins when the user first writes.
2. The user's message is sent and delivered at normal speed. The answer follows when it is ready.
3. The bot's messages are marked as the bot's (`chat.pangea.support_bot`), so they can be told apart from a person's message sent from the same account.

## Which messages get an answer

- **What a person writes in a support chat**, meaning a direct chat between one user and Support: text, or a picture, voice message or file, with or without words.
- **Edits get no new answer**, and neither do messages from other bots, automated notices, or anything the Support account sends.
- **The bot sees the recent chat.** The last 20 messages with words from the past 24 hours go with each question. A picture counts when the chat holds a description of it.
- **The bot is told what a picture shows.** The choreographer describes each picture once, and the description is kept in the chat, as Pangea Bot does. A picture that is too large is left out, and the user still gets an answer to their words.

## When a user asks for another reply

- **A user can ask for a redo of a reply, as with other bot messages** (Will, 2026-12-31), and say what was wrong with it. The new reply takes the old one's place. When no new reply comes, the old one stays.
- **Only the bot's latest reply can be redone, and only once.** A reply saying that the team was told cannot be redone, and nothing is redone during a quiet period.

## When the bot stays out

- **After an escalation that reached the team.** The bot's reply is marked `chat.pangea.support_escalated`, and the [quiet period](../../../.github/.github/instructions/support.instructions.md#what-a-user-sees) starts. When the team could not be reached, the bot keeps answering.
- **After a person writes as Support, even with no escalation before it** (Will, 2026-12-30). The same quiet period applies, but a user who presses the button to ask for a person still reaches the team.
- **A report sent during a quiet period is still saved.** The bot does not reply, and the team is not pinged for it.
- **The chat itself is the record.** The bot reads the marks and times of the messages in the chat to know whether to stay out. There is no separate list to keep.

**Accepted limit** (Will, 2026-12-30): a message broadcast from the Support account to many users quiets the bot in each of those chats.

## When no answer comes

- **The choreographer fails or takes over a minute.** The error is captured. The user is told that this is an automated message, that the bot cannot answer now, and which email address reaches us. This text is in English only, and the team is not pinged.
- **The server restarts while an answer is being written.** That answer is lost, and the user has to write again.

## Moderation

**The Support account is exempt from [message moderation](moderation.instructions.md)** (Will, 2026-12-30). The exemption covers the bot's replies and anything a person writes as Support. What the user writes in the support chat is moderated like any other message. The exemption is a server setting, and Synapse refuses to start when the bot is on without it.

## Turning it on

The bot is off until a server's settings name the Support account. With incomplete settings, Synapse refuses to start.
