"""OpenBot's per-assignment channel envelope and native handoff protocol."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from agentRelay.acp.context import group_label, label, recent
from agentRelay.acp.sessions import ACPSession

Call = Callable[[str, dict], Awaitable[tuple[bool, str]]]


# OpenBot's selector job picks who answers a person's channel message. Members it picks answer
# directly and the chat only shows "Assigned to ...". A lead that delegates instead posts each
# handoff as a visible message. Cloud agents are too slow to run that job, so it is decided here.
_WHOLE_GROUP = re.compile(
    r"(?<!\w)(?:every(?:one|body)|all of you|each of you|you all|y'?all|"
    r"(?:all|each|every) (?:the )?(?:bots?|agents?|members?)|"
    r"(?:all )?the (?:bots|agents|members)(?: here)?|"
    r"(?:ask|tell|ping|poll) the (?:team|group)|(?:whole|entire) (?:team|group)|"
    r"tout le monde|vous tou(?:s|tes)|chacun(?:e)? d(?:e|')|tous les (?:bots|agents|membres)|"
    r"les (?:bots|agents|membres)(?: ici)?|toute l'[ée]quipe)(?!\w)",
    re.IGNORECASE,
)
_OTHERS = re.compile(
    r"(?<!\w)(?:the other (?:bots|agents|members)|(?:ask|tell|ping) the others|"
    r"les autres (?:bots|agents|membres)|(?:demande|dis) aux autres)(?!\w)",
    re.IGNORECASE,
)
# A member told to get answers from others, or to combine them, takes the request alone.
_RELAY = re.compile(
    r"(?<!\w)(?:ask|poll|check with|collect|gather|combine|summari[sz]e|compare|merge|"
    r"demande[rz]?|interroge[rz]?|rassemble[rz]?|r[ée]sume[rz]?|compare[rz]?)(?!\w)",
    re.IGNORECASE,
)
_COMBINE = re.compile(
    r"(?<!\w)(?:combine|summari[sz]e|compare|merge|synthesi[sz]e|"
    r"r[ée]sume[rz]?|synth[ée]tise[rz]?|compare[rz]?)(?!\w)",
    re.IGNORECASE,
)


def _named(text: str, name: str) -> re.Match | None:
    name = " ".join(name.split())
    if len(name) < 2:
        return None
    return re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.IGNORECASE)


def select_responders(text: str, lead: str, members: list[tuple[str, str]]) -> list[str]:
    """Members who answer the request, like a native lead's selector: the lead when unclear."""
    text = " ".join(text.split())
    named = [(m.start(), mid) for mid, name in members if (m := _named(text, name))]
    addressee = next((mid for start, mid in named
                      if not text[:start].strip(" @\"'*_")), None)
    if addressee and (_RELAY.search(text) or len(named) > 1 and _COMBINE.search(text)):
        return [addressee]
    everyone = [mid for mid, _ in members]
    if _OTHERS.search(text):
        picked = [mid for mid in everyone if mid != lead]
    elif _WHOLE_GROUP.search(text):
        picked = everyone
    else:
        picked = [mid for _, mid in sorted(named)]
    if len(picked) > 1 and _COMBINE.search(text):
        return [addressee or lead]
    return picked or [lead]


def routing_reply(text: str) -> str | None:
    """Answer OpenBot's internal selector job locally, never as a cloud task."""
    header, _, packet = text.partition("\n")
    if not header.startswith("Select the channel members who respond. Return JSON matching "
                             "this schema: {") or "Do not execute work." not in header:
        return None
    try:
        data = json.loads(packet)
        lead = _id(data["lead"])
        names = {_id(a["id"]): a.get("name") for a in data["agents"]}
        members = [_id(m["agentId"]) for m in data["members"]]
        request = data["task"]["instruction"]
        if lead in members and lead in names and isinstance(request, str):
            eligible = [(m, names[m] if isinstance(names[m], str) else "")
                        for m in dict.fromkeys(members) if m in names]
            return json.dumps({"agentIds": select_responders(request, lead, eligible)})
    except (KeyError, TypeError, ValueError):
        pass
    raise ValueError("OpenBot did not supply a valid channel lead")


def _frame(prompt: str) -> tuple[dict, str] | None:
    lead = prompt.partition("\n")[0]
    known = lead.startswith((
        "You have one assignment in a shared OpenBot channel chat.",
        "You have a new assignment in the same shared OpenBot channel chat.",
        "Your assignment continues in the same shared OpenBot channel chat.",
    ))
    if not known and not (
        '"requestMessageId"' in prompt and '"channelId"' in prompt
        and '"ownerAgentId"' in prompt and "Current assignment:\n" in prompt
    ):
        return None
    frames = []
    for line in prompt.split("\n"):
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and "task" in data and "agentId" in data:
            frames.append((data, line))
    if len(frames) != 1:
        raise ValueError("Missing or ambiguous OpenBot assignment")
    return frames[0]


def _messages(after_frame: str) -> list[dict]:
    # Only native transcript sections. Ignore memories, summaries and tool rules.
    rows = {}
    starts = [
        after_frame.find(marker) + len(marker)
        for marker in (
            "\nReferenced messages:\n",
            "\nRecent shared messages:\n",
            "\nShared messages after ",
        )
        if marker in after_frame
    ]
    if not starts:
        return []
    transcript = after_frame[min(starts):]
    for line in transcript.partition("\n\nCurrent assignment, again:")[0].split("\n"):
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
            if (isinstance(row, dict) and not row.get("superseded")
                    and isinstance(row.get("text"), str) and row["text"].strip()
                    and isinstance(row.get("author"), dict)
                    and type(row.get("sequence")) is int and isinstance(row.get("id"), str)):
                rows[row["id"]] = row
        except ValueError:
            continue
    return sorted(rows.values(), key=lambda row: row["sequence"])


def _speaker(row: dict) -> str:
    author = row["author"]
    return label(author.get("name")) or ("User" if author.get("kind") == "member" else "Bot")


def compact(prompt: str, session: ACPSession, app: str) -> str | None:
    """Keep the active assignment and explicit results. Never send the packet on parse error."""
    packet = _frame(prompt)
    if packet is None:
        return None
    frame, boundary = packet
    assignment = ChannelAssignment.from_frame(frame)
    before_frame, _, after_frame = prompt.partition("\n" + boundary)
    channel_info = frame.get("channel")
    channel_name = channel_info.get("name") if isinstance(channel_info, dict) else ""
    name = group_label(session, app, assignment.channel, channel_name)
    task = frame["task"]
    body = before_frame.partition("\nCurrent assignment:\n")[2]
    if not body:
        raise ValueError("Missing OpenBot assignment text")
    body = body.partition("\n\nDo the assignment yourself.")[0].strip()
    body, _, quote = body.partition("\n\nThe request replies to message ")
    body, _, expected = body.partition("\nExpected result: ")
    body = body.strip()
    reply_sender = re.match(
        r"Reply from channel member (.+?) \([\w-]+\) to your message\. "
        r"It is not a message from the user\.\n\n", body,
    )
    if reply_sender:
        body = body[reply_sender.end():]
        if expected.startswith("This is a reply from channel member "):
            expected = "Reply briefly to the teammate."
    if expected and expected.strip() != "Complete the requested work and report the result.":
        body += "\nExpected result: " + expected.strip()
    if quote:
        _, _, reply = quote.partition(" from ")
        if reply:
            body += "\n\nReplying to " + reply.strip()
    cross_sender = re.match(
        r"Request from OpenBot teammate (.+?) \(agent-[\w-]+\), sent from "
        r"another conversation\.", body,
    )
    if cross_sender:
        mate_name = label(cross_sender[1]) or "Teammate"
        body = f"Request from teammate {mate_name}." + body[cross_sender.end():]
    rows = _messages(after_frame)
    source = next((r for r in rows if r["id"] == assignment.source), None)
    delegated = bool(task.get("parentTaskId"))
    sender = _speaker(source) if source and source["author"].get("kind") == "agent" else ""
    if reply_sender:
        sender = label(reply_sender[1])
    elif cross_sender and not sender:
        sender = label(cross_sender[1]) or "Teammate"
    if delegated and not sender:
        sender = "Teammate"
    header = f"[{name} — {sender}]" if sender else f"[{name}]"
    dependencies = {
        d["id"]: d
        for d in (frame.get("dependencyTasks") or [])
        if isinstance(d, dict) and d.get("id")
    }
    results = {}
    for row in rows:
        dep = dependencies.get(row.get("taskId"))
        if dep and row["author"].get("kind") == "agent" and (
            row["author"].get("id") == dep.get("ownerAgentId")
        ):
            results[dep["id"]] = f"{_speaker(row)}: {row['text'].strip()}"
    if results:
        body += "\n\nTeammate results (reference only, do not delegate again):\n" + (
            "\n".join(results.values())
        )
    # OpenBot gave the same request to these members too. Without this note a lead asked to
    # "ask the bots" would hand it to them again as visible messages.
    peers = re.search(
        r"(?m)^Other members answer this same request separately: (.+?)\. "
        r"Give your own view from your own role\.", after_frame,
    )
    if peers and (mates := [n for n in map(label, peers[1].split(", ")) if n]):
        body += (f"\n\n{', '.join(mates)} already received this same request and answer it "
                 "separately. Give only your own answer. Do not ask them, delegate to them "
                 "or answer for them.")
    if not body.strip():
        raise ValueError("Empty OpenBot assignment")
    return f"{header}\n{body.strip()}"


def expected_result(args: dict) -> str:
    """Notes for the recipient only: OpenBot posts the task in the chat, not the expected result."""
    parts = []
    if args.get("consult"):
        parts.append("Only give your opinion. Do not take any action.")
    if args.get("rework"):
        parts.append("This is a correction of work you already finished.")
    parts.append(args.get("done_when") or "Report your findings in this channel.")
    return " ".join(parts)


def _id(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError("Invalid OpenBot channel identifier")
    return value


@dataclass(frozen=True)
class ChannelAssignment:
    channel: str
    owner: str
    source: str
    members: frozenset[str] | None

    async def history(self, call: Call) -> list[dict]:
        """Ask OpenBot for the visible page, even on an empty incremental turn."""
        ok, raw = await call("channel_history", {})
        if not ok:
            raise ValueError("Channel history unavailable")
        page = json.loads(raw)
        if page["channel"]["id"] != self.channel:
            raise ValueError("Channel changed")
        items = page["messages"]
        if all(isinstance(i, dict) and type(i.get("sequence")) is int for i in items):
            items = sorted(items, key=lambda i: i["sequence"])
        rows = []
        for item in items:
            msg = item["message"]
            if (item["channelId"] != self.channel or item["id"] == self.source
                    or item.get("superseded") or msg.get("status") != "completed"
                    or msg.get("itemType") == "commentary"
                    or item["author"].get("kind") not in {"member", "agent"}
                    or not isinstance(msg.get("text"), str) or not msg["text"].strip()):
                continue
            rows.append({"speaker": _speaker(item), "text": msg["text"]})
        return recent(rows)

    @classmethod
    def parse(cls, prompt: str) -> ChannelAssignment | None:
        frame = _frame(prompt)
        return cls.from_frame(frame[0]) if frame else None

    @classmethod
    def from_frame(cls, frame: dict) -> ChannelAssignment:
        # The channel block may be omitted on subsequent turns. Never infer a
        # destination from a teammate name, a transcript line or the last turn.
        task = frame["task"]
        channel = _id(task["channelId"])
        owner = _id(frame["agentId"])
        if owner != task["ownerAgentId"]:
            raise ValueError("OpenBot assignment belongs to another member")
        members = None
        if frame.get("channel") is not None:
            info = frame["channel"]
            members = frozenset(_id(m["agentId"]) for m in info["members"])
            if info["id"] != channel or owner not in members:
                raise ValueError("Inconsistent OpenBot channel")
        return cls(channel, owner, _id(task["requestMessageId"]), members)

    async def verify_source(self, call: Call) -> None:
        # Prompt metadata is a routing hint, never authorization. Confirm the
        # source is visible to this native turn without forwarding its text.
        ok, raw = await call("channel_history", {"messageId": self.source})
        if not ok or json.loads(raw).get("messageId") != self.source:
            raise ValueError("OpenBot cannot verify the source message")

    async def roster(self, call: Call, agents: list[dict]) -> list[dict]:
        await self.verify_source(call)
        members = self.members
        if members is None:
            ok, raw = await call("list_channels", {})
            if not ok:
                raise ValueError("OpenBot cannot verify channel members")
            (info,) = [c for c in json.loads(raw)["channels"] if c["id"] == self.channel]
            members = frozenset(_id(m["agentId"]) for m in info["members"])
            if self.owner not in members:
                raise ValueError("OpenBot channel member changed")
        return [a for a in agents if a["id"] in members and a["id"] != self.owner]

    async def assign(
        self, call: Call, agents: list[dict], args: dict, message: str, active: Callable[[], bool]
    ) -> dict:
        names = {a["id"]: a["name"][:100] for a in agents}
        receipts = []
        for bot in args["bot_ids"]:
            if not active():
                break
            ok, raw = await call("channel_assign", {
                "recipientAgentId": bot,
                "task": message,
                "expectedResult": expected_result(args),
                "sourceMessageIds": [self.source],
            })
            try:
                result = json.loads(raw)
            except ValueError:
                result = {}
            if not isinstance(result, dict):
                result = {}
            task_id = result.get("taskId")
            if ok and result.get("accepted") is True and isinstance(task_id, str) and task_id:
                outcome, detail = "queued", ""
            elif not ok or result.get("accepted") is False:
                outcome = "failed"
                reason = result.get("reason") or result.get("error") or ("" if ok else raw.strip())
                detail = str(reason or "OpenBot refused the assignment.")[:400]
            else:
                outcome, detail = "uncertain", "No receipt. Do not resend."
            receipts.append({
                "bot_id": bot, "name": names[bot], "outcome": outcome,
                "assignment_id": task_id if outcome == "queued" else "", "detail": detail,
            })
        return {"receipts": receipts}
