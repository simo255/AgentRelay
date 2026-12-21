"""Every problem the dashboard can report: what it means, why, and how to fix it."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Problem:
    title: str
    what: str
    why: str
    steps: tuple[str, ...]


PROBLEMS: dict[str, Problem] = {
    "not_read": Problem(
        "The agent has not opened this message",
        "AgentRelay has the message, but the agent did not read it within two minutes.",
        "The agent is asleep, its wake-up signal is off, or its connection has expired.",
        (
            "Open the agent's own app and check whether it is waiting for your approval.",
            "Ask it: “Check your AgentRelay tasks.” If that works, only the wake-up is broken.",
            "Follow the wake-up step for this agent again on the Setup page.",
        ),
    ),
    "no_reply": Problem(
        "The agent read this message but has not replied",
        "The agent opened the message more than two minutes ago and has not sent a result.",
        "It may still be working. Most often, it is waiting for your approval in its own app.",
        (
            "Open the agent's own app and look for a question or an approval request.",
            "Long work such as browsing can take several minutes. Give it time before resending.",
            "If it asks every time, add the standing rule from the Setup page to its chat.",
        ),
    ),
    "mausbot_reply": Problem(
        "OpenMausBot has not sent its answer back",
        "OpenMausBot received the message, but AgentRelay has no result after two minutes.",
        "Its webhook prompt probably tells it to answer in its own chat only.",
        (
            "Open the webhook in OpenMausBot and use the prompt from the Setup page.",
            "Check that the agent-relay MCP server is enabled in OpenMausBot.",
            "Send a new message. The old one will not be answered by itself.",
        ),
    ),
    "delivery": Problem(
        "The wake-up did not reach the agent",
        "The message is saved, but the agent could not be notified. AgentRelay tries "
        "again for about 8 minutes when it can.",
        "There is no active subscription, or the wake-up address is missing or unreachable.",
        (
            "Check the agent in the list at the top for a connection problem.",
            "Follow its wake-up step again on the Setup page.",
            "The message stays available: ask the agent to check its AgentRelay tasks.",
        ),
    ),
    "timeout": Problem(
        "No reply before the time limit",
        "The chat stopped waiting, so this request was closed. If the agent was already working, "
        "its late reply is still saved here. For an OpenMausBot chat, it also goes to "
        "the webhook if you set one.",
        "The agent did not wake up, waited for an approval, or needed more time.",
        (
            "Open the agent's own app and check for an approval request.",
            "Check whether the work was done anyway before sending it again.",
            "For long work, raise ACP_TIMEOUT_SEC. "
            "Default: 900 seconds for Dots and Gemini, 1800 for Muse.",
        ),
    ),
    "auth": Problem(
        "Access was refused",
        "A service rejected the credentials used for this request.",
        "The token is wrong, expired, or belongs to another agent.",
        (
            "Reconnect AgentRelay in the agent's app.",
            "On the approval page, choose the identity of that exact agent.",
            "For OpenMausBot or OpenBot, check that HUB_API_TOKEN is the same on both sides.",
        ),
    ),
    "failed": Problem(
        "The agent reported a failure",
        "The agent finished this request without succeeding.",
        "Its reply or the technical details usually give the reason.",
        (
            "Read the reply and the technical details of this exchange.",
            "Fix the cause, then send the message again.",
        ),
    ),
    "notifications_off": Problem(
        "Automatic wake-up is turned off",
        "Messages wait until the agent checks for them by itself.",
        "DOTS_MCP_EVENTS_ENABLED is false.",
        ("Set DOTS_MCP_EVENTS_ENABLED=true in .env.", "Restart AgentRelay."),
    ),
    "no_subscription": Problem(
        "Dots is not subscribed",
        "Dots can connect, but nothing wakes it when a message arrives.",
        "The subscription was never created, or ChatGPT removed it.",
        (
            "In ChatGPT, refresh the AgentRelay connector.",
            "Send Dots the activation prompt from the Setup page.",
        ),
    ),
    "subscription_expired": Problem(
        "The Dots subscription needs renewal",
        "Dots may stop waking up for new messages.",
        "The renewal date of its subscription has passed or cannot be read.",
        ("Send Dots the activation prompt from the Setup page again.",),
    ),
    "watch_stopped": Problem(
        "Muse is not watching for messages",
        "Nothing has read the wake-up address in the last two minutes.",
        "Muse's computer sleeps when idle. This is normal between two scheduled checks. Otherwise, "
        "the watch was stopped, never created, or cannot reach this server.",
        (
            "Ask Muse: “Is my AgentRelay watch still running?”",
            "If not, send it the watch prompt from the Setup page.",
            "Check that the wake-up address opens in a browser without signing in.",
        ),
    ),
    "muse_wake_refused": Problem(
        "Muse can no longer be woken",
        "AgentRelay could not use your muse.ai login to wake Muse. Messages wait for its next "
        "scheduled check.",
        "The login file is missing, incomplete or expired, or Meta now refuses this unofficial "
        "call.",
        (
            "Open muse.ai in your browser and check that you are signed in.",
            "Write a new login file with the optional wake-up step of the Setup page. No restart "
            "is needed.",
            "Send Muse a message. This warning goes away once the wake-up works.",
            "If it fails again, empty MUSE_SESSION_PATH in .env and restart AgentRelay.",
        ),
    ),
    "muse_approval": Problem(
        "Muse needs your approval",
        "Muse stopped before an action that only you can allow. AgentRelay never approves for you.",
        "Muse asks before some actions, such as contacting a new site.",
        (
            "Read the request in the chat or in Muse, then allow or refuse it in Muse.",
            "The chat continues by itself if you answer within 15 minutes.",
        ),
    ),
    "approval_missed": Problem(
        "It needed your approval",
        "The agent stopped at a step that only you can allow, so there is no answer.",
        "AgentRelay never approves anything for you.",
        (
            "Open the agent's own app and look for the approval request. For Gemini, open the "
            "discussion that AgentRelay uses, not your main one.",
            "Allow or refuse it there, then send the message again if you still need it.",
        ),
    ),
    "uncertain": Problem(
        "It is not known whether the agent got this message",
        "The connection was lost after the message left, so no reply could be read.",
        "AgentRelay does not send it again by itself, because the agent could do the work twice.",
        (
            "Open the agent's own app and check whether it did the work.",
            "If it did not, send the message again.",
        ),
    ),
    "gemini_signed_out": Problem(
        "Gemini can no longer be woken",
        "Google asks for a new sign-in, so AgentRelay cannot send messages to Gemini.",
        "The session file is missing, or Google ended the session. This can happen when the same "
        "session is used in two places.",
        (
            "On your computer, run python integrations/gemini/login.py and sign in.",
            "Copy the new session file to your server, at the address in GEMINI_SESSION_PATH. No "
            "restart is needed.",
            "Send the message again. This warning goes away once the new file is there.",
        ),
    ),
    "muse_quota_high": Problem(
        "Muse has used most of its quota",
        "Muse has used at least 80% of its current usage allowance.",
        "Your Muse plan has a usage limit that resets over time.",
        (
            "Open the Muse card on the dashboard to see the percentage and reset time.",
            "Keep heavier work for after the reset if you still need Muse today.",
        ),
    ),
    "muse_quota_critical": Problem(
        "Muse is close to its quota limit",
        "Muse has used at least 95% of its current usage allowance.",
        "Your Muse plan has a usage limit that resets over time.",
        (
            "Open the Muse card on the dashboard to see the percentage and reset time.",
            "Wait for the reset before sending more Muse work if you can.",
        ),
    ),
    "muse_quota": Problem(
        "Muse has used all of its quota",
        "Muse has no usage left, so it cannot answer for now.",
        "Your Muse plan has a usage limit that resets over time.",
        (
            "Open the Muse card on the dashboard to see when usage resets.",
            "Send the message again after that. The warning goes away once usage is available.",
        ),
    ),
    "login_expiring": Problem(
        "The connection expires soon",
        "This agent will lose access to AgentRelay within seven days.",
        "Connections last 30 days, then need your approval again.",
        ("Reconnect AgentRelay in the agent's app and choose the same identity.",),
    ),
    "login_expired": Problem(
        "The connection has expired",
        "This agent can no longer read messages or reply.",
        "Connections last 30 days, then need your approval again.",
        ("Reconnect AgentRelay in the agent's app and choose the same identity.",),
    ),
}

STATES = {
    "queued": ("Waiting", "Saved by AgentRelay. The agent has not been notified yet."),
    "turn": ("Next in line", "The agent is still on an earlier message. This one follows by "
             "itself."),
    "sent": ("Delivered", "The wake-up was sent. The agent has not opened the message yet."),
    "read": ("Working", "The agent opened the message and has not replied yet."),
    "answered": ("Answered", "The reply was received and returned to the sender."),
    "stopped": ("Stopped", "You stopped it from the chat or this dashboard. Nothing to fix."),
    "problem": ("Problem", "Something needs your attention. Open the exchange to see the fix."),
}

AGENT_STATES = {
    "active": ("Active", "It contacted AgentRelay in the last five minutes."),
    "ready": ("Ready", "Its wake-up works. It should open a new message quickly."),
    "asleep": ("Asleep", "It cannot be woken now. It reads its messages at its next check, or when "
               "you ask it to. This is normal for Claude Duet and Grok, and for Muse or Gemini "
               "without their optional wake-up."),
    "disconnected": ("Disconnected", "It never connected, its connection expired, or Dots lost its "
                     "wake-up. Reconnect it from the Setup page."),
}
