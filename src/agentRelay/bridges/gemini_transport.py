"""HTTP transport for Gemini Agent GraphQL subscription turns.

Authentication is owned by the caller. This module never reads browser
profiles, spawns a browser, or retries a request whose delivery is uncertain.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

ORIGIN = "https://gemini.google.com"
AGENT = f"{ORIGIN}/agent"
ENDPOINT = f"{ORIGIN}/_/BardChatUi/graphql/schemas/GEMINI_WEB_GRAPHQL/executeSubscription"
MAX_BYTES = 4 * 1024 * 1024
# Each step of a streamed reply repeats the text written so far, so a long one is large.
MAX_STREAM_BYTES = 32 * 1024 * 1024
TURN_SEC = 180

_BLOCKED_PHASES = frozenset({"FAILED", "STOPPED", "HANDED_OFF", "REQUIRES_CLIENT_ACTION"})
_STREAM_PREFIX = ")]}'"
_CHUNK_SIZE = 16384


class Rejected(RuntimeError):
    """Raised when a Gemini Agent request or response violates expected guarantees."""


class SignedOut(Rejected):
    """Google requires a fresh sign-in. Raised before sending a message."""


@dataclass(frozen=True, repr=False)
class Session:
    """Authorized session tokens and optional conversation continuation markers."""

    xsrf: str
    client_context: str
    signature: str
    conversation: str = ""
    parent_request: str = ""
    parent_response: str = ""


@dataclass(frozen=True)
class Candidate:
    """Completed reply metadata and text returned from a single Agent turn."""

    conversation: str = field(repr=False)
    request: str = field(repr=False)
    response: str = field(repr=False)
    text: str = field(repr=False)
    elapsed: float
    turn: str


def payload(prompt: str, turn: str, session: Session) -> dict[str, Any]:
    """Build the GraphQL subscription request body for one Agent turn.

    Omitting identifiers starts a new Agent discussion. `isAgentDirectMessage`
    must remain False so messages stay out of the user's primary discussion.
    """
    identifiers: dict[str, str] = {}
    if session.conversation:
        identifiers["conversationId"] = session.conversation
    if session.parent_request:
        identifiers["parentRequestId"] = session.parent_request
    if session.parent_response:
        identifiers["parentResponseId"] = session.parent_response

    request_body: dict[str, Any] = {
        "query": {"text": prompt, "isZeroStatePrompt": False},
        "enableTokenStreaming": True,
        "disableQuiz": False,
        "clientCapabilities": ["AST", "MULTI_MODE_PICKER"],
        "isAgentChat": True,
        "userSelectedFeatureMode": "FEATURE_MODE_REMY",
        "clientTurnId": turn,
        "identifiers": identifiers,
    }
    return {
        "querySignature": session.signature,
        "variables": {
            "input": {"request": request_body, "clientTurnId": turn},
            "turnConnections": [],
            "sidebarConnections": [],
            "isAgentDirectMessage": False,
        },
    }


def frames(raw: bytes | bytearray) -> Iterator[Any]:
    """Yield decoded JSON objects from a prefixed array or comma-delimited stream."""
    body = raw.decode("utf-8").removeprefix(_STREAM_PREFIX).strip()
    if not body:
        return
    if body.startswith("["):
        yield from json.loads(body)
        return

    decoder = json.JSONDecoder()
    offset = 0
    total = len(body)
    while offset < total:
        while offset < total and body[offset].isspace():
            offset += 1
        if offset >= total:
            break
        item, offset = decoder.raw_decode(body, offset)
        yield item
        while offset < total and body[offset].isspace():
            offset += 1
        if offset < total and body[offset] == ",":
            offset += 1
            while offset < total and body[offset].isspace():
                offset += 1
            if offset >= total:
                raise Rejected("truncated stream")


def _extract_reply_text(choice: dict[str, Any]) -> str:
    value = choice.get("markdownResponse") or choice.get("textResponse")
    if isinstance(value, dict):
        value = value.get("text")
    if not isinstance(value, str) or not value.strip():
        raise Rejected("invalid final reply")
    return value.strip()


def _validate_scope(
    objects: tuple[dict[str, Any], ...],
    turn: str,
    expected_conversation: str,
    current_conversation: str | None,
    conv_node: dict[str, Any],
) -> str | None:
    conversation = current_conversation
    for node in objects:
        if node.get("clientTurnId", turn) != turn:
            raise Rejected("different turn")
        if node.get("isAgentChat") is False:
            raise Rejected("regular chat")
        if node.get("isAgentDirectMessage") is True:
            raise Rejected("the user's main discussion")
        cid = node.get("conversationId") or (node.get("id") if node is conv_node else None)
        if cid:
            if (expected_conversation and cid != expected_conversation) or (
                conversation and cid != conversation
            ):
                raise Rejected("different conversation")
            conversation = cid
    return conversation


def parse(raw: bytes | bytearray, turn: str, expected: str) -> tuple[str, str, str, str]:
    """Extract (conversation_id, request_id, response_id, answer_text) from a stream.

    The last completed text wins. What follows a completed answer never loses it.
    """
    conversation: str | None = None
    request_id = ""
    response_id = ""
    final_answer: str | None = None

    for item in frames(raw):
        if not isinstance(item, dict) or item.get("errors") or item.get("error"):
            if final_answer:
                break
            raise Rejected("stream error")

        gen = (item.get("data") or {}).get("generate")
        if not gen:
            continue

        phase = gen.get("phase")
        if gen.get("error") or phase in _BLOCKED_PHASES:
            if final_answer:
                break
            state = phase if phase in _BLOCKED_PHASES else "error"
            raise Rejected(f"turn blocked or interrupted: {state}")

        turn_node = gen.get("turn") or {}
        ids_node = turn_node.get("currentTurnIdentifiers") or {}
        conv_node = gen.get("conversation") or {}
        resp_node = turn_node.get("response") or turn_node

        conversation = _validate_scope(
            (gen, conv_node, turn_node, ids_node, resp_node),
            turn=turn,
            expected_conversation=expected,
            current_conversation=conversation,
            conv_node=conv_node,
        )
        request_id = ids_node.get("requestId") or request_id

        # Intermediate frames may carry text; accept only completed turns.
        if phase != "COMPLETED":
            continue

        mode = (resp_node.get("featureModeInResponse") or {}).get("featureModeUsedInResponse")
        if mode and "REMY" not in mode:
            raise Rejected("regular chat")

        selected_id = resp_node.get("selectedResponseId")
        choices = [
            choice
            for choice in resp_node.get("modelResponses", [])
            if not selected_id or choice.get("responseId") == selected_id
        ]
        if not choices and final_answer:
            continue
        if len(choices) != 1:
            raise Rejected("missing or ambiguous reply")

        final_answer = _extract_reply_text(choices[0])
        response_id = choices[0].get("responseId") or response_id

    if not final_answer or not conversation:
        raise Rejected("missing final reply or conversation")
    return conversation, request_id, response_id, final_answer


def _read_bounded(response: Any, max_bytes: int, deadline: float | None = None) -> bytes:
    buf = bytearray()
    for chunk in response.iter_bytes(chunk_size=_CHUNK_SIZE):
        if len(buf) + len(chunk) > max_bytes:
            raise Rejected("response limit")
        if deadline is not None and time.monotonic() > deadline:
            raise Rejected("response limit")
        buf.extend(chunk)
    return bytes(buf)


def preflight(client: Any) -> None:
    """Confirm the authenticated client can open the Gemini Agent page without redirecting."""
    with client.stream("GET", AGENT, follow_redirects=False, timeout=15) as response:
        if response.is_redirect:
            target = response.url.join(response.headers.get("location", ""))
            if target.path.startswith("/app"):
                raise Rejected("regular chat redirect")
            raise Rejected("sign-in or redirect")
        if response.status_code != 200 or str(response.url) != AGENT:
            raise Rejected("Agent page unavailable")
        try:
            raw = _read_bounded(response, MAX_BYTES)
        except Rejected as exc:
            raise Rejected("Agent page unavailable") from exc
        if "SNlM0e" not in raw.decode("utf-8", "replace"):
            raise Rejected("Google sign-in required. No POST sent.")


def send(client: Any, session: Session, prompt: str, *, page_checked: bool = False) -> Candidate:
    """Send one prompt to Gemini Agent and return the completed Candidate reply."""
    if not prompt.strip():
        raise Rejected("empty prompt")
    started = time.monotonic()
    if not page_checked:
        preflight(client)
    if not session or not all((session.xsrf, session.client_context, session.signature)):
        raise Rejected("dedicated authenticated session required")

    turn = str(uuid.uuid4())
    headers = {
        "Origin": ORIGIN,
        "Referer": AGENT,
        "Accept": "application/json",
        "X-Framework-XSRF-Token": session.xsrf,
        "x-goog-ext-525001261-bin": session.client_context,
    }
    with client.stream(
        "POST",
        ENDPOINT,
        headers=headers,
        json=payload(prompt, turn, session),
        follow_redirects=False,
        timeout=90,
    ) as response:
        if response.status_code != 200 or str(response.url) != ENDPOINT:
            raise Rejected("delivery unconfirmed")
        raw = _read_bounded(response, MAX_STREAM_BYTES, deadline=started + TURN_SEC)

    try:
        cid, request_id, response_id, answer = parse(raw, turn, session.conversation)
    except (ValueError, TypeError, AttributeError) as exc:
        raise Rejected("invalid stream") from exc
    return Candidate(cid, request_id, response_id, answer, time.monotonic() - started, turn)
