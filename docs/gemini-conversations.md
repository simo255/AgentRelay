[Documentation](README.md) / [Direct Gemini](../integrations/gemini/README.md) / Conversations

# Keep Gemini conversations separate

With [direct delivery](../integrations/gemini/README.md), each ACP session can continue its own Gemini discussion.
A group uses its group key. The relay keeps these discussions separate from the main Gemini Agent conversation.

| What you want | What to do |
| --- | --- |
| Follow up on a previous answer | Continue in the same chat with the same gateway sessions file. |
| Start over in this chat | Wait for the current request to finish, then send `/new` or `/new Compare these menus`. |
| Check which conversation is active | Send `/status`. After a reset it includes the conversation number. |
| Renew your sign-in | Replace the login file only. Keep the neighboring thread files. |
| Find a pending approval | Check the relay's conversation in Gemini, including the phone app if it is missing on the web. |

`/new` changes the key for future requests. It leaves existing Gemini history intact.
Separate keys still use one account and one direct worker. Requests can wait behind another chat.

## What the relay saves

With `GEMINI_SESSION_PATH` ending in `gemini_session.json`, the relay keeps two kinds of state beside it.

| File | Contents |
| --- | --- |
| `gemini_session.threads.json` | Up to 500 recently updated entries, keyed by ACP session or group and reset generation |
| `gemini_session.thread.json` | Fallback discussion for requests without a thread key |

Each entry stores the conversation, request and response IDs from the last answer.
Keep the directory writable and private. If saved state is unreadable, the relay refuses to continue.
Restore a known good copy before retrying. Do not delete the shared map to reset one chat.

```mermaid
flowchart LR
    A["Dinner chat"] --> B["Quote"] --> C["Cheaper menu"]
    A -->|"/new"| D["New discussion"]
    E["Travel chat"] --> F["Separate discussion"]
```

## Why the parent IDs matter

In early tests on 20 December 2026, sending just a conversation ID made earlier messages disappear from
the web view. The new request lacked `parentRequestId` and `parentResponseId`.
Two replies to the same parent could also hide one branch on the web while both remained visible on the phone.

That observation did not establish that Google deleted any data. The interface is undocumented.
AgentRelay now saves all three IDs and uses Agent mode without targeting the main direct-message discussion.
See the [experiment log](../integrations/gemini/EXPERIMENTS.md) and [conversation tests](../tests/test_gemini_conversation.py).
