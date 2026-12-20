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

AgentRelay no longer writes in the main Agent discussion. It has one discussion of its own, shared
by every chat that reaches Gemini through AgentRelay. Its requests are still Gemini Agent requests
(`isAgentChat`, `FEATURE_MODE_REMY`) but leave out `isAgentDirectMessage`, which means the main
discussion.

- The first message has no IDs, so Gemini opens a new discussion.
- After each answer, the three IDs are saved in `gemini_session.thread.json`, next to the session
  file. The next message follows them, also after a restart or a new sign-in.
- If that file cannot be read, nothing is sent.
- A reply that Google says did not come from Gemini Agent is refused.

Gemini shows this discussion in the normal chat list, not on the Agent page. It does not know what
was said in the main discussion.

To start a new discussion, or if you deleted this one in Gemini, stop AgentRelay, delete
`gemini_session.thread.json` and start it again.

## What is known and what is a guess

Tested live on 2026-12-20:

- In the main discussion, without the parent IDs the earlier messages vanished from the page.
- Two messages that follow the same one hide each other on the website only. The phone app showed
  both, and Gemini still remembered the hidden one.
- A message sent as described above was answered by Gemini Agent in a discussion of its own, and the
  main discussion did not change.

How Google stores the messages is a guess, because this interface is not documented. What happens
when the saved discussion was deleted in Gemini is not tested.
