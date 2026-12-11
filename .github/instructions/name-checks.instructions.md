---
applyTo: "synapse_pangea_chat/name_checks/**,tests/*name_check*"
description: "How the homeserver checks a display name or username before it is saved, for every account and in every app, and what happens when the check refuses a name or cannot run."
---

# Name Checks

**Partly implemented** ([client#10023](https://github.com/pangeachat/client/issues/10023)): display names, usernames and names set at sign-up go through all three checks below, and the Google username page checks as the person types. Self-harm incidents are **intended — not yet implemented**.

Classmates and teachers see a student's display name and username wherever the student appears. The homeserver checks each name before it saves it, so a student cannot show a slur or a sexual joke to a class. The why is the org [trust-and-safety doc](../../../.github/.github/instructions/trust-and-safety.instructions.md)'s.

## What a person sees

1. **Changing a display name**: a refused name is not saved, and the old name stays. The app tells the person that an automatic filter refused the name and asks them to choose another. As in chat, the message names the rule, never the word that matched, so it cannot be used to probe the word lists.
2. **Choosing a username at email sign-up**: a refused username is refused before the verification email is sent, with the same kind of message.
3. **Signing up with Google**: the username page checks the username as the person types, so a refused one shows on the page before they submit. The server also checks the name copied from the Google account, which becomes the display name. If that name is refused, the person's username is used instead, and sign-up goes on.

## Which names are checked

- **Every account.** A student usually picks a username and a first display name before joining any course, so a check limited to students in courses would miss most names.
- **Display names and usernames.** A username can never change after sign-up, so a username the check misses stays until the account is replaced.
- **Every save, whoever makes it**, a server admin's included.
- **Names saved before the check** are not checked again.

## Where the check runs

The server checks every name, because any Matrix app can change a name, and a check in the Pangea app alone would be easy to get around.

- **Changing a display name:** Synapse saves every change to a display name through one internal step, whatever the app or route. The module wraps that step, so a refused name comes back from Synapse's standard endpoint as an ordinary error. That step is private Synapse code, so the hook follows the rule in [delayed push](delayed-push.instructions.md#synapse-private-api-requirement): off unless configured, pinned to a checked Synapse version, and checked again on every Synapse upgrade.
- **A name set at sign-up** is stored with the new account and skips that step, whether it is the username at email sign-up, the Google name, or a name given by a server admin or the module. The module checks it when the account is created.
- **Per-chat names are turned off** on the server. Matrix otherwise lets a person set a different name in one chat, which no check sees.
- **Usernames:** the module's [sign-up endpoint](register-email.instructions.md) checks the username and says why it refused. Other routes refuse it too, answering only "Rate limited", so the module does not start unless every sign-in provider shows Synapse's username page; without it a person is refused on every try.

## What counts as a bad name

Three checks, in order, and the first to refuse decides:

1. **The word lists** chat [moderation](moderation.instructions.md) uses, both of them, and its phone-number rule. Chat blocks only on the short list; a name is refused on either.
2. **The moderation service's scores**, at limits set for names. A bare name gives the service little to go on, so a bad name scores far lower than a bad sentence, and chat's limits would pass most bad names.
3. **A check written just for names**, in the choreographer, for what the scores miss: joke names that sound rude, hate figures and codes, and insults.

**A name that reads as self-harm** is refused, and recorded as an incident on the Safety page of every course the student is in, so their teachers can follow up. A student in no course reaches no teacher.

## When the check cannot run

When the moderation service or the check written for names is down, the name is checked by the checks that still answer, the word lists at least. If it passes them, it is saved, and the miss is reported to Sentry. Sign-up and renaming keep working during an outage, as activity rating comments do.

## Open questions

- **Accounts the module creates from a school's records,** such as a Canvas roster import: check those names too, or trust the school's records.
- **A wrong refusal:** no one can save a name the check refuses, a server admin included. Should staff be able to save it anyway?
- **Names that pose as staff,** such as "Pangea Support": out of scope for now.
