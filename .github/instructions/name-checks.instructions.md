---
applyTo: "synapse_pangea_chat/name_checks/**,tests/*name_check*"
description: "How the homeserver checks a display name or username before it is saved, for every account and in every app, and what happens when the check refuses a name or cannot run."
---

# Name Checks

**Intended — not yet implemented** ([client#10023](https://github.com/pangeachat/client/issues/10023)).

Classmates and teachers see a student's display name and username wherever the student appears. The homeserver checks each name before it saves it, so a student cannot show a slur or a sexual joke to a class. The why is the org [trust-and-safety doc](../../../.github/.github/instructions/trust-and-safety.instructions.md)'s.

## What a person sees

1. **Changing a display name**: a refused name is not saved, and the old name stays. The app tells the person that an automatic filter refused the name and asks them to choose another. As in chat, the message names the rule, never the word that matched, so it cannot be used to probe the word lists.
2. **Choosing a username at email sign-up**: a refused username is refused before the verification email is sent, with the same kind of message.
3. **Signing up with Google**: the username page checks the username as the person types, so a refused one shows on the page before they submit. The server also checks the name copied from the Google account, which becomes the display name. If that name is refused, the person's username is used instead, and sign-up goes on.

## Which names are checked

- **Every account.** A student usually picks a username and a first display name before joining any course, so a check limited to students in courses would miss most names.
- **Display names and usernames.** A username can never change after sign-up, so a username the check misses stays until the account is replaced.
- **Names saved before the check** are not checked again.

## Where the check runs

The server checks every name, because any Matrix app can change a name, and a check in the Pangea app alone would be easy to get around.

- **Display names:** Synapse saves every display name through one internal step, whatever the app or route. The module wraps that step, so a refused name comes back from Synapse's standard endpoint as an ordinary error. That step is private Synapse code, so the hook follows the rule in [delayed push](delayed-push.instructions.md#synapse-private-api-requirement): off unless configured, pinned to a checked Synapse version, and checked again on every Synapse upgrade.
- **Usernames:** the module's [sign-up endpoint](register-email.instructions.md) checks the username and says why it refused. Other sign-up routes are refused through Synapse's own username check, which can only answer with a vague error.

## What counts as a bad name

The check uses the word lists and the choreographer's moderation service that chat [moderation](moderation.instructions.md) uses. Which of them refuse a name, and at what scores, is still open (below).

## When the check cannot run

When the moderation service is down, the name is checked against the word lists only. If it passes, it is saved, and the miss is reported to Sentry. Sign-up and renaming keep working during an outage, as activity rating comments do.

## Open questions

- **The rule**, for Satvik, who owns moderation: limits per category, whether the full word list refuses names, and whether a prompt written for names is needed to catch joke names and hate codes. A trial is on client#10023.
- **A name that reads as self-harm:** refuse it, or save it and record an incident, as chat does with a message.
- **Accounts the module creates from a school's records,** such as a Canvas roster import: check those names too, or trust the school's records.
- **Names that pose as staff,** such as "Pangea Support": out of scope for now.
