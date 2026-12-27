"""HTTP transport for Gemini Agent GraphQL subscription turns.

Authentication is owned by the caller. This module never reads browser
profiles, spawns a browser, or retries a request whose delivery is uncertain.
"""

from __future__ import annotations

import base64
import json
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from agentRelay.core.agents import GEMINI_DEFAULT_EFFORT, normalize_gemini_effort

ORIGIN = "https://gemini.google.com"
AGENT = f"{ORIGIN}/agent"
ENDPOINT = f"{ORIGIN}/_/BardChatUi/graphql/schemas/GEMINI_WEB_GRAPHQL/executeSubscription"
DEFAULT_UPLOAD_URL = "https://push.clients6.google.com/upload/"
UPLOAD_TENANT = "bard-storage"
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


_CAPABILITIES = (4, 33, 22, 6, 16, 19, 20, 38)


@dataclass(frozen=True)
class EffortSpec:
    mode_category_enum: str
    mode_category_num: int
    thinking_level_enum: str
    thinking_level_num: int
    turn_sec: int


# BG3 mode categories and thinking levels (from https://github.com/xsser/agx).
# Note: Google silently downgrades THINKING_LEVEL_DEEP_THINK (3) to STANDARD (1),
# so THINKING_LEVEL_EXTENDED (2) is the highest effective thinking level.
GEMINI_EFFORT_SPECS: dict[str, EffortSpec] = {
    "low": EffortSpec("", 1, "", 0, TURN_SEC),
    "medium": EffortSpec("MODE_CATEGORY_PRO", 3, "THINKING_LEVEL_EXTENDED", 2, 300),
    "high": EffortSpec("MODE_CATEGORY_ULTRA", 8, "THINKING_LEVEL_MEDIUM", 4, 420),
    "ultra": EffortSpec("MODE_CATEGORY_ULTRA", 8, "THINKING_LEVEL_EXTENDED", 2, 600),
}


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    current = int(value)
    while True:
        byte = current & 0x7F
        current >>= 7
        out.append(byte | 0x80 if current else byte)
        if not current:
            return bytes(out)


def _pv(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(value)


def _pb(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def _ps(field_num: int, text: str) -> bytes:
    return _pb(field_num, text.encode("utf-8"))


def _pp(field_num: int, values: tuple[int, ...]) -> bytes:
    return _pb(field_num, b"".join(_encode_varint(v) for v in values))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@dataclass(frozen=True, repr=False)
class Session:
    """Authorized session tokens and optional conversation continuation markers."""

    xsrf: str
    client_context: str
    signature: str
    conversation: str = ""
    parent_request: str = ""
    parent_response: str = ""
    upload_feed: str = ""
    upload_pctx: str = ""
    upload_url: str = ""
    bl: str = ""
    locale: str = "en-US"
    f_sid: str = ""
    snlm0e: str = ""
    available_models: tuple[tuple[str, str], ...] = ()


def mode_id_for(session: Session, mode_category_enum: str) -> str:
    """Return the account's modeId matching mode_category_enum, or empty string."""
    if not mode_category_enum:
        return ""
    for cat, mid in session.available_models:
        if cat == mode_category_enum and mid:
            return mid
    return ""


def _build_ext_headers(session: Session, turn: str, spec: EffortSpec) -> dict[str, str]:
    """Encode BG3 x-goog-ext-* binary headers (adapted from https://github.com/xsser/agx)."""
    raw = _pv(1, 1)
    if mid := mode_id_for(session, spec.mode_category_enum):
        raw += _ps(5, mid)
    raw += _ps(7, session.locale or "en-US")
    raw += _pp(9, _CAPABILITIES)
    raw += _pv(15, spec.mode_category_num)
    if spec.thinking_level_num > 0:
        raw += _pv(16, spec.thinking_level_num)
    raw += _ps(17, str(uuid.uuid4()))
    raw += _pb(18, _ps(1, session.bl))
    raw += _ps(28, "UTC")
    return {
        "x-goog-ext-525001261-bin": _b64(raw),
        "x-goog-ext-73010989-bin": _b64(_pv(1, 0)),
        "x-goog-ext-525005358-bin": _b64(_ps(1, turn) + _pv(2, 1)),
        "x-goog-ext-73010990-bin": _b64(_pv(1, 0) + _pv(2, 0) + _pv(3, 0)),
    }


@dataclass(frozen=True)
class Candidate:
    """Completed reply metadata and text returned from a single Agent turn."""

    conversation: str = field(repr=False)
    request: str = field(repr=False)
    response: str = field(repr=False)
    text: str = field(repr=False)
    elapsed: float
    turn: str
    model_name: str = ""
    resolved_mode_category: str = ""
    thinking_level: str = ""


def upload_blob(client: Any, session: Session, data: bytes, mime_type: str) -> str:
    """Upload one attachment natively to Google's Scotty endpoint and return its blobId."""
    if not session.upload_feed or not data:
        raise Rejected("Gemini upload unavailable")
    upload_url = session.upload_url or DEFAULT_UPLOAD_URL
    mime = (mime_type or "application/octet-stream").split(";")[0].strip()
    base_headers: dict[str, str] = {
        "Origin": ORIGIN,
        "Referer": AGENT,
        "Push-ID": session.upload_feed,
        "X-Tenant-Id": UPLOAD_TENANT,
    }
    if session.upload_pctx:
        base_headers["X-Client-Pctx"] = session.upload_pctx

    start_resp = client.post(
        upload_url,
        headers={
            **base_headers,
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Header-Content-Length": str(len(data)),
            "X-Goog-Upload-Header-Content-Type": mime,
        },
        follow_redirects=False,
        timeout=20,
    )
    if start_resp.status_code != 200:
        raise Rejected("file upload failed")
    target = (
        start_resp.headers.get("x-goog-upload-url")
        or start_resp.headers.get("location")
        or upload_url
    )

    final_resp = client.post(
        target,
        headers={
            **base_headers,
            "X-Goog-Upload-Command": "upload, finalize",
            "X-Goog-Upload-Offset": "0",
            "Content-Type": mime,
        },
        content=data,
        follow_redirects=False,
        timeout=60,
    )
    if final_resp.status_code != 200:
        raise Rejected("file upload failed")

    blob_id = (
        final_resp.headers.get("x-goog-upload-header-blob-id")
        or final_resp.headers.get("x-goog-upload-blob-id")
        or final_resp.headers.get("x-goog-upload-id")
    )
    if not blob_id:
        text = final_resp.text.strip()
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                for key in ("blobId", "scottyBlobId", "blob_ref", "blobRef", "id"):
                    val = parsed.get(key)
                    if isinstance(val, str) and val.strip():
                        blob_id = val.strip()
                        break
        except ValueError:
            blob_id = text
    if not blob_id:
        raise Rejected("file upload failed")
    return blob_id


def payload(
    prompt: str,
    turn: str,
    session: Session,
    attachments: list[dict[str, Any]] | None = None,
    *,
    effort: str = GEMINI_DEFAULT_EFFORT,
) -> dict[str, Any]:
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

    query: dict[str, Any] = {"text": prompt, "isZeroStatePrompt": False}
    if attachments:
        query["attachments"] = attachments

    request_body: dict[str, Any] = {
        "query": query,
        "enableTokenStreaming": True,
        "disableQuiz": False,
        "clientCapabilities": ["AST", "MULTI_MODE_PICKER"],
        "isAgentChat": True,
        "userSelectedFeatureMode": "FEATURE_MODE_REMY",
        "clientTurnId": turn,
        "identifiers": identifiers,
    }
    norm_effort = normalize_gemini_effort(effort) or GEMINI_DEFAULT_EFFORT
    if norm_effort != GEMINI_DEFAULT_EFFORT:
        spec = GEMINI_EFFORT_SPECS[norm_effort]
        if spec.mode_category_enum:
            request_body["requestedModeCategory"] = spec.mode_category_enum
            if mid := mode_id_for(session, spec.mode_category_enum):
                request_body["requestedModeId"] = mid
        if spec.thinking_level_enum:
            request_body["requestedThinkingLevel"] = spec.thinking_level_enum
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


def _parse_with_meta(
    raw: bytes | bytearray, turn: str, expected: str
) -> tuple[str, str, str, str, dict[str, str]]:
    """Extract reply identifiers, answer text, and model attribution metadata.

    Model attribution field extraction adapted from https://github.com/xsser/agx.
    The last completed text wins. What follows a completed answer never loses it.
    """
    conversation: str | None = None
    request_id = ""
    response_id = ""
    final_answer: str | None = None
    model_meta: dict[str, str] = {}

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

        for src_key, dst_key in (
            ("modelAttributionName", "model_name"),
            ("resolvedModeCategory", "resolved_mode_category"),
            ("thinkingLevel", "thinking_level"),
        ):
            val = resp_node.get(src_key)
            if isinstance(val, str) and val.strip():
                model_meta[dst_key] = val.strip()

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

        chosen = choices[0]
        for src_key, dst_key in (
            ("modelAttributionName", "model_name"),
            ("resolvedModeCategory", "resolved_mode_category"),
            ("thinkingLevel", "thinking_level"),
        ):
            val = chosen.get(src_key)
            if isinstance(val, str) and val.strip():
                model_meta[dst_key] = val.strip()

        final_answer = _extract_reply_text(chosen)
        response_id = chosen.get("responseId") or response_id

    if not final_answer or not conversation:
        raise Rejected("missing final reply or conversation")
    return conversation, request_id, response_id, final_answer, model_meta


def parse(raw: bytes | bytearray, turn: str, expected: str) -> tuple[str, str, str, str]:
    """Extract (conversation_id, request_id, response_id, answer_text) from a stream.

    The last completed text wins. What follows a completed answer never loses it.
    """
    return _parse_with_meta(raw, turn, expected)[:4]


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


def send(
    client: Any,
    session: Session,
    prompt: str,
    *,
    page_checked: bool = False,
    attachments: list[tuple[str, str, bytes]] | None = None,
    effort: str = GEMINI_DEFAULT_EFFORT,
) -> Candidate:
    """Send one prompt to Gemini Agent and return the completed Candidate reply."""
    if not prompt.strip():
        raise Rejected("empty prompt")
    started = time.monotonic()
    if not page_checked:
        preflight(client)
    if not session or not all((session.xsrf, session.client_context, session.signature)):
        raise Rejected("dedicated authenticated session required")

    query_attachments: list[dict[str, Any]] | None = None
    if attachments:
        query_attachments = [
            {
                "name": name,
                "blob": {
                    "blobId": upload_blob(client, session, data, mime_type),
                    "mimeType": (mime_type or "application/octet-stream").split(";")[0].strip(),
                },
            }
            for name, mime_type, data in attachments
        ]

    turn = str(uuid.uuid4())
    norm_effort = normalize_gemini_effort(effort) or GEMINI_DEFAULT_EFFORT
    spec = GEMINI_EFFORT_SPECS[norm_effort]
    headers = {
        "Origin": ORIGIN,
        "Referer": AGENT,
        "Accept": "application/json",
        "X-Framework-XSRF-Token": session.xsrf,
        "x-goog-ext-525001261-bin": session.client_context,
    }
    if norm_effort != GEMINI_DEFAULT_EFFORT and session.bl:
        headers.update(_build_ext_headers(session, turn, spec))
    with client.stream(
        "POST",
        ENDPOINT,
        headers=headers,
        json=payload(prompt, turn, session, attachments=query_attachments, effort=norm_effort),
        follow_redirects=False,
        timeout=max(90, spec.turn_sec),
    ) as response:
        if response.status_code != 200 or str(response.url) != ENDPOINT:
            raise Rejected("delivery unconfirmed")
        raw = _read_bounded(response, MAX_STREAM_BYTES, deadline=started + spec.turn_sec)

    try:
        cid, request_id, response_id, answer, model_meta = _parse_with_meta(
            raw, turn, session.conversation
        )
    except (ValueError, TypeError, AttributeError) as exc:
        raise Rejected("invalid stream") from exc
    return Candidate(
        cid,
        request_id,
        response_id,
        answer,
        time.monotonic() - started,
        turn,
        model_name=model_meta.get("model_name", ""),
        resolved_mode_category=model_meta.get("resolved_mode_category", ""),
        thinking_level=model_meta.get("thinking_level", ""),
    )
