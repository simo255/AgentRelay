# How a Gemini conversation works

In Gemini, a conversation is not a list you append to. It is a chain, where each message points to
the one before it:

```text
"hello"  <-  "what's 2+2?"  <-  "and 3+3?"
```

A message that continues a discussion names three things:

- `conversationId`: which discussion
- `parentRequestId`: the message it follows
- `parentResponseId`: the answer it follows

To show the discussion, Gemini seems to start at the newest message and walk back through those
links.

## How AgentRelay once wiped a discussion

Early versions of the direct wake-up left out the two parent IDs. To Gemini, that meant "this is
the first message of the discussion". The newest message had nothing behind it, so the page showed
only that one:

```text
"hello"  <-  "what's 2+2?"        (no longer reachable)

"12 + 30?"                        <-- the page now starts and ends here
```

It is probably the same mechanism as editing your first message in an AI chat: everything after it
disappears, because you started a new branch from the top.

Gemini Agent has only one discussion, so the new start took the place of the old one. Nothing
looked wrong: Google accepted every message, Gemini answered correctly, and no delete request was
ever sent. Sending only `conversationId` did not help. The sign was in the page's own data:
`parentTurnIdentifiers` was `null`.

## What AgentRelay does now

Before each message, `latest_turn` in `src/agentRelay/bridges/gemini_session.py` reads the IDs of
the last message from the Agent page. If it cannot find them, AgentRelay sends nothing. If you
change this code, check on the Agent page that the previous message is still there after a send.

## What is known and what is a guess

Tested live on 2026-12-20: without the parent IDs the earlier messages vanished from the page, and
with them the previous message stayed. How Google stores the messages is a guess, because this
interface is not documented. The old messages may still exist as a disconnected branch, or they may
be deleted.
