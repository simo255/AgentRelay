"""Bearer token, credential-bound identity, UI auth, and OAuth 2.1 PKCE."""

from __future__ import annotations

import base64
import hashlib
import html
import ipaddress
import json
import logging
import re
import secrets
import time
from collections import defaultdict, deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import (
    HTTPAuthorizationCredentials,
    HTTPBasic,
    HTTPBasicCredentials,
    HTTPBearer,
)
from starlette.types import ASGIApp, Receive, Scope, Send

from agentRelay.config import Settings
from agentRelay.core.agents import AGENTS, agent_from_login_url
from agentRelay.core.private_state import write_private_json

logger = logging.getLogger(__name__)
_bearer_scheme = HTTPBearer(auto_error=False)
_basic_scheme = HTTPBasic(auto_error=False)
DEFAULT_ACCESS_TOKEN_TTL = 2592000  # 30 days
OAUTH_RATE_LIMIT_MAX = 10
OAUTH_RATE_LIMIT_WINDOW_SEC = 60.0
RATE_BUCKETS_MAX = 1000
OAUTH_REGISTER_MAX_BODY_BYTES = 16 * 1024  # 16 KiB
OAUTH_MAX_REDIRECT_URIS = 10
OAUTH_MAX_REDIRECT_URI_LENGTH = 2048
OAUTH_MAX_CLIENTS = 100
OAUTH_UNAPPROVED_CLIENT_TTL_SEC = 3600.0  # 1 hour


class OAuthClientCapacityError(RuntimeError):
    """Raised when the OAuth client store is full of approved/active clients."""


def validate_redirect_uri(uri: Any) -> str:
    """Validate a single OAuth redirect URI for type, length, and scheme."""
    if not isinstance(uri, str) or not uri:
        raise ValueError("Each redirect_uri must be a non-empty string")
    if len(uri) > OAUTH_MAX_REDIRECT_URI_LENGTH:
        raise ValueError(
            f"redirect_uri exceeds maximum length of {OAUTH_MAX_REDIRECT_URI_LENGTH} characters"
        )
    if not is_valid_redirect_uri(uri):
        raise ValueError("Invalid redirect_uri scheme")
    return uri


def validate_redirect_uris(redirect_uris: Any) -> list[str]:
    """Validate, bound, and deduplicate a list of OAuth redirect URIs."""
    if not isinstance(redirect_uris, list) or not redirect_uris:
        raise ValueError("redirect_uris must be a non-empty list")
    if len(redirect_uris) > OAUTH_MAX_REDIRECT_URIS:
        raise ValueError(f"redirect_uris cannot exceed {OAUTH_MAX_REDIRECT_URIS} entries")
    validated = [validate_redirect_uri(u) for u in redirect_uris]
    return list(dict.fromkeys(validated))
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def is_valid_redirect_uri(uri: str) -> bool:
    """Validate an OAuth 2.1 redirect_uri (HTTPS or loopback HTTP, no userinfo/fragment)."""
    if not isinstance(uri, str) or not uri:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in uri):
        return False
    if "#" in uri:
        return False
    try:
        parsed = urlparse(uri)
        _ = parsed.port
    except ValueError:
        return False
    if parsed.fragment:
        return False
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return False
    scheme = parsed.scheme.lower()
    if scheme == "https":
        return True
    if scheme == "http" and hostname in _LOOPBACK_HOSTS:
        return True
    return False


def client_key(request: Request) -> str:
    """Address to count attempts by. One IPv6 user owns a whole /64, so it counts as one."""
    host = request.client.host if request.client else "unknown"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if address.version == 6 and not address.ipv4_mapped:
        return str(ipaddress.ip_network((int(address), 64), strict=False))
    return host


def same_secret(given: str, expected: str) -> bool:
    # compare_digest refuses text with accents, which anyone can type in a password field.
    return secrets.compare_digest(given.encode(), expected.encode())


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    """Identity bound to the authenticated credential."""

    agent_id: str
    is_admin: bool = False


current_principal: ContextVar[AuthenticatedPrincipal | None] = ContextVar(
    "current_principal", default=None
)


@dataclass
class OAuthClient:
    """Dynamically registered OAuth 2.1 client."""

    client_id: str
    client_name: str
    redirect_uris: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    approved: bool = False


@dataclass
class AuthCodeRecord:
    """Short-lived authorization code bound to a PKCE challenge and agent_id."""

    code: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    code_challenge_method: str
    expires_at: float
    agent_id: str = "dots"


@dataclass
class AccessTokenRecord:
    """Issued OAuth Bearer access token bound to an agent_id."""

    token: str
    client_id: str
    expires_at: float
    agent_id: str = "dots"


class AuthManager:
    """Manages static Bearer tokens, per-agent tokens, and OAuth 2.1 PKCE flows."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.clients: dict[str, OAuthClient] = {}
        self.auth_codes: dict[str, AuthCodeRecord] = {}
        self.access_tokens: dict[str, AccessTokenRecord] = {}
        self._agent_tokens: dict[str, str] = self._parse_agent_tokens(
            settings.agent_api_tokens
        )
        self._rate_buckets: dict[str, deque[float]] = defaultdict(deque)
        self._state_path = (
            Path(settings.oauth_state_path) if settings.oauth_state_path else None
        )
        self._load_state()

    @staticmethod
    def _parse_agent_tokens(raw: str) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for item in raw.split(","):
            part = item.strip()
            if "=" not in part:
                continue
            agent_id, token = part.split("=", maxsplit=1)
            aid = agent_id.strip().lower()
            tok = token.strip()
            if aid in AGENTS and tok:
                mapping[tok] = aid
        return mapping

    def _load_state(self) -> None:
        if not self._state_path or not self._state_path.exists():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to load OAuth state from %s: %s", self._state_path, exc)
            return

        now = time.time()
        for c in data.get("clients", []):
            cid = str(c.get("client_id", ""))
            if cid:
                raw_created = c.get("created_at")
                try:
                    created_at = float(raw_created) if raw_created is not None else now
                except (TypeError, ValueError):
                    created_at = now
                self.clients[cid] = OAuthClient(
                    client_id=cid,
                    client_name=str(c.get("client_name", "MCP Client")),
                    redirect_uris=[str(u) for u in c.get("redirect_uris", [])],
                    created_at=created_at,
                    approved=bool(c.get("approved", False)),
                )

        for t in data.get("access_tokens", []):
            tok = str(t.get("token", ""))
            exp = float(t.get("expires_at", 0))
            if tok:
                client_id = str(t.get("client_id", ""))
                self.access_tokens[tok] = AccessTokenRecord(
                    token=tok,
                    client_id=client_id,
                    expires_at=exp,
                    agent_id=str(t.get("agent_id", "dots")),
                )
                if client_id in self.clients:
                    self.clients[client_id].approved = True

    def _is_client_approved(self, client_id: str, now: float) -> bool:
        """Return True if the client is approved or owns an active token or auth code."""
        client = self.clients.get(client_id)
        if client is not None and client.approved:
            return True
        if any(
            t.client_id == client_id and t.expires_at > now
            for t in self.access_tokens.values()
        ):
            return True
        if any(
            c.client_id == client_id and c.expires_at > now
            for c in self.auth_codes.values()
        ):
            return True
        return False

    def _prune_clients(self, now: float | None = None, reserve: int = 0) -> None:
        """Prune stale unapproved clients and evict oldest unapproved clients over capacity."""
        current = time.time() if now is None else now
        self.auth_codes = {
            k: v for k, v in self.auth_codes.items() if v.expires_at > current
        }

        stale_ids = [
            cid
            for cid, client in self.clients.items()
            if not self._is_client_approved(cid, current)
            and (current - client.created_at) >= OAUTH_UNAPPROVED_CLIENT_TTL_SEC
        ]
        for cid in stale_ids:
            del self.clients[cid]

        max_allowed = max(0, OAUTH_MAX_CLIENTS - reserve)
        if len(self.clients) <= max_allowed:
            return

        unapproved = sorted(
            (
                (client.created_at, cid)
                for cid, client in self.clients.items()
                if not self._is_client_approved(cid, current)
            ),
            key=lambda item: (item[0], item[1]),
        )
        for _, cid in unapproved:
            if len(self.clients) <= max_allowed:
                break
            del self.clients[cid]

    def _save_state(self) -> None:
        if not self._state_path:
            return
        # An expired login stays until a newer one replaces it, so that its problem stays visible.
        now = time.time()
        newest: dict[str, float] = {}
        for t in self.access_tokens.values():
            newest[t.agent_id] = max(t.expires_at, newest.get(t.agent_id, 0))
        self.access_tokens = {
            k: t for k, t in self.access_tokens.items()
            if t.expires_at > now or t.expires_at == newest[t.agent_id]
        }
        self._prune_clients(now=now)
        payload = {
            "clients": [
                {
                    "client_id": c.get_id if hasattr(c, "get_id") else c.client_id,
                    "client_name": c.client_name,
                    "redirect_uris": c.redirect_uris,
                    "created_at": c.created_at,
                    "approved": c.approved,
                }
                for c in self.clients.values()
            ],
            "access_tokens": [
                {
                    "token": t.token,
                    "client_id": t.client_id,
                    "expires_at": t.expires_at,
                    "agent_id": t.agent_id,
                }
                for t in self.access_tokens.values()
            ],
        }
        try:
            write_private_json(self._state_path, payload)
        except Exception as exc:
            logger.warning("Failed to save OAuth state to %s: %s", self._state_path, exc)

    def limit_reached(self, key: str) -> bool:
        """True if this key used all its attempts of the last minute."""
        cutoff = time.monotonic() - OAUTH_RATE_LIMIT_WINDOW_SEC
        if len(self._rate_buckets) > RATE_BUCKETS_MAX:
            for old in [k for k, b in self._rate_buckets.items() if not b or b[-1] < cutoff]:
                del self._rate_buckets[old]
        bucket = self._rate_buckets.get(key, ())
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        return len(bucket) >= OAUTH_RATE_LIMIT_MAX

    def check_rate_limit(self, key: str) -> bool:
        """Count one attempt. False, and not counted, if the limit is reached."""
        if self.limit_reached(key):
            return False
        self._rate_buckets[key].append(time.monotonic())
        return True

    @property
    def base_url(self) -> str:
        return self.settings.hub_base_url.rstrip("/")

    def authenticate_bearer(self, token: str | None) -> AuthenticatedPrincipal | None:
        """Resolve Bearer token to an AuthenticatedPrincipal or None."""
        if not token:
            return None
        if self.settings.hub_api_token and secrets.compare_digest(
            token, self.settings.hub_api_token
        ):
            return AuthenticatedPrincipal(agent_id="admin", is_admin=True)

        for agent_tok, agent_id in self._agent_tokens.items():
            if secrets.compare_digest(token, agent_tok):
                return AuthenticatedPrincipal(agent_id=agent_id, is_admin=False)

        record = self.access_tokens.get(token)
        if record is None or time.time() > record.expires_at:
            return None
        return AuthenticatedPrincipal(agent_id=record.agent_id, is_admin=False)

    def verify_bearer_token(self, token: str | None) -> bool:
        """Validate either admin Bearer, per-agent Bearer, or active OAuth access token."""
        return self.authenticate_bearer(token) is not None

    def register_client(
        self, client_name: str, redirect_uris: list[str]
    ) -> OAuthClient:
        """Register a dynamic OAuth client (RFC 7591)."""
        validated_uris = validate_redirect_uris(redirect_uris)
        now = time.time()
        self._prune_clients(now=now, reserve=1)
        if len(self.clients) >= OAUTH_MAX_CLIENTS:
            raise OAuthClientCapacityError("Maximum number of registered OAuth clients reached")
        client_id = f"ab_{secrets.token_urlsafe(16)}"
        client = OAuthClient(
            client_id=client_id,
            client_name=(client_name or "MCP Client")[:128],
            redirect_uris=validated_uris,
            created_at=now,
            approved=False,
        )
        self.clients[client_id] = client
        self._save_state()
        return client

    def ensure_client(self, client_id: str, redirect_uri: str) -> OAuthClient:
        """Return existing client or register it after admin approval (reconnect)."""
        if redirect_uri and len(redirect_uri) > OAUTH_MAX_REDIRECT_URI_LENGTH:
            raise ValueError(
                f"redirect_uri exceeds maximum length of {OAUTH_MAX_REDIRECT_URI_LENGTH} characters"
            )
        existing = self.clients.get(client_id)
        if existing is not None:
            changed = not existing.approved
            existing.approved = True
            if changed:
                self._save_state()
            return existing
        now = time.time()
        self._prune_clients(now=now, reserve=1)
        if len(self.clients) >= OAUTH_MAX_CLIENTS:
            raise OAuthClientCapacityError("Maximum number of registered OAuth clients reached")
        client = OAuthClient(
            client_id=client_id,
            client_name=f"MCP Client ({client_id[:12]})",
            redirect_uris=[redirect_uri] if redirect_uri else [],
            created_at=now,
            approved=True,
        )
        self.clients[client_id] = client
        self._save_state()
        return client

    def create_auth_code(
        self,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str = "S256",
        agent_id: str = "dots",
        ttl_seconds: int = 300,
    ) -> str:
        """Issue a short-lived authorization code bound to agent_id."""
        if client_id in self.clients:
            self.clients[client_id].approved = True
        code = secrets.token_urlsafe(32)
        self.auth_codes[code] = AuthCodeRecord(
            code=code,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            expires_at=time.time() + ttl_seconds,
            agent_id=agent_id,
        )
        return code

    def exchange_code(
        self,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
        ttl_seconds: int = DEFAULT_ACCESS_TOKEN_TTL,
    ) -> AccessTokenRecord:
        """Exchange an authorization code + PKCE verifier for a Bearer access token."""
        record = self.auth_codes.pop(code, None)
        if record is None or time.time() > record.expires_at:
            raise ValueError("Invalid or expired authorization code")
        if record.client_id != client_id:
            raise ValueError("client_id mismatch")
        if record.redirect_uri != redirect_uri:
            raise ValueError("redirect_uri mismatch")

        if record.code_challenge_method != "S256":
            raise ValueError(f"Unsupported code_challenge_method: {record.code_challenge_method}")
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        if not secrets.compare_digest(computed, record.code_challenge):
            raise ValueError("Invalid PKCE code_verifier")

        token = f"ab_tok_{secrets.token_urlsafe(32)}"
        access = AccessTokenRecord(
            token=token,
            client_id=client_id,
            expires_at=time.time() + ttl_seconds,
            agent_id=record.agent_id,
        )
        if client_id in self.clients:
            self.clients[client_id].approved = True
        self.access_tokens[token] = access
        self._save_state()
        return access


_ALLOWED_SCHEMES = frozenset({"http", "https"})
_IPV6_HOST_RE = re.compile(r"\[([0-9A-Fa-f:.]+)\](?::([1-9][0-9]{0,4}))?")
_IPV4_HOST_RE = re.compile(r"([0-9]{1,3}(?:\.[0-9]{1,3}){3})(?::([1-9][0-9]{0,4}))?")
_HOSTNAME_RE = re.compile(
    r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*)"
    r"(?::([1-9][0-9]{0,4}))?"
)


def _valid_port(port_str: str | None) -> bool:
    if port_str is None:
        return True
    port = int(port_str)
    return 1 <= port <= 65535


def _parse_valid_host(raw: str) -> tuple[str, str] | None:
    """Validate RFC 3986 host[:port] syntax; return (hostname, canonical_host_port)."""
    if not raw or len(raw) > 260:
        return None

    m = _IPV6_HOST_RE.fullmatch(raw)
    if m:
        ip_str, port_str = m.groups()
        if not _valid_port(port_str):
            return None
        try:
            normalized = str(ipaddress.IPv6Address(ip_str))
        except ValueError:
            return None
        host_port = f"[{normalized}]:{port_str}" if port_str else f"[{normalized}]"
        return normalized, host_port

    m = _IPV4_HOST_RE.fullmatch(raw)
    if m:
        ip_str, port_str = m.groups()
        if not _valid_port(port_str):
            return None
        try:
            normalized = str(ipaddress.IPv4Address(ip_str))
        except ValueError:
            return None
        host_port = f"{normalized}:{port_str}" if port_str else normalized
        return normalized, host_port

    m = _HOSTNAME_RE.fullmatch(raw)
    if m:
        hostname, port_str = m.groups()
        if len(hostname) > 253 or not _valid_port(port_str):
            return None
        if all(label.isdigit() for label in hostname.split(".")):
            return None
        normalized = hostname.lower()
        host_port = f"{normalized}:{port_str}" if port_str else normalized
        return normalized, host_port

    return None


def _fallback_allowed_hosts(fallback: str) -> frozenset[str]:
    host = urlparse(fallback).hostname
    if not host:
        return frozenset()
    try:
        return frozenset({str(ipaddress.ip_address(host))})
    except ValueError:
        return frozenset({host.lower()})


def resolve_base_url(
    headers: dict[bytes, bytes],
    scheme: str,
    fallback: str,
    *,
    client_host: str | None = None,
    settings: Settings | None = None,
) -> str:
    canonical_fallback = fallback.rstrip("/")
    norm_headers = {k.lower(): v for k, v in headers.items()}
    trusted = settings.is_trusted_proxy(client_host) if settings is not None else False

    if trusted:
        raw_host = norm_headers.get(b"x-forwarded-host") or norm_headers.get(b"host")
        raw_proto = norm_headers.get(b"x-forwarded-proto")
        proto = (
            raw_proto.decode("latin-1").split(",")[0].strip().lower()
            if raw_proto is not None
            else scheme.strip().lower()
        )
    else:
        raw_host = norm_headers.get(b"host")
        proto = scheme.strip().lower()

    if proto not in _ALLOWED_SCHEMES or not raw_host:
        return canonical_fallback

    host_str = raw_host.decode("latin-1").split(",")[0].strip()
    parsed = _parse_valid_host(host_str)
    if parsed is None:
        return canonical_fallback

    hostname, host_port = parsed
    allowed = (
        settings.allowed_hostnames()
        if settings is not None
        else _fallback_allowed_hosts(canonical_fallback)
    )
    if hostname not in allowed:
        return canonical_fallback

    return f"{proto}://{host_port}".rstrip("/")


class MCPAuthMiddleware:
    """ASGI middleware enforcing Bearer/OAuth 2.1 authentication on /mcp."""

    def __init__(self, app: ASGIApp, auth_manager: AuthManager) -> None:
        self.app = app
        self.auth_manager = auth_manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        auth_header = headers.get(b"authorization", b"").decode("latin-1")
        token: str | None = None
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()

        principal = self.auth_manager.authenticate_bearer(token)
        if principal is None:
            client = scope.get("client")
            base = resolve_base_url(
                headers,
                scope.get("scheme", "http"),
                self.auth_manager.base_url,
                client_host=client[0] if client else None,
                settings=self.auth_manager.settings,
            )
            metadata_url = f"{base}/.well-known/oauth-protected-resource"
            response = JSONResponse(
                {"error": "unauthorized", "detail": "Valid Bearer token required"},
                status_code=401,
                headers={
                    "WWW-Authenticate": f'Bearer resource_metadata="{metadata_url}"',
                },
            )
            await response(scope, receive, send)
            return

        ctx_token = current_principal.set(principal)
        try:
            await self.app(scope, receive, send)
        finally:
            current_principal.reset(ctx_token)


def create_oauth_router(auth_manager: AuthManager) -> APIRouter:
    """Create RFC 9728 / RFC 8414 / OAuth 2.1 PKCE endpoints."""
    router = APIRouter(tags=["oauth"])

    def _req_base(request: Request) -> str:
        raw_headers = {
            k.lower().encode("latin-1"): v.encode("latin-1")
            for k, v in request.headers.items()
        }
        return resolve_base_url(
            raw_headers,
            request.url.scheme,
            auth_manager.base_url,
            client_host=request.client.host if request.client else None,
            settings=auth_manager.settings,
        )

    @router.get("/.well-known/oauth-protected-resource")
    @router.get("/.well-known/oauth-protected-resource/mcp")
    async def protected_resource_metadata(request: Request) -> dict[str, Any]:
        base = _req_base(request)
        return {
            "resource": f"{base}/mcp",
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
            "scopes_supported": ["mcp:tools"],
        }

    @router.get("/.well-known/oauth-authorization-server")
    @router.get("/.well-known/openid-configuration")
    async def authorization_server_metadata(request: Request) -> dict[str, Any]:
        base = _req_base(request)
        return {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": ["mcp:tools"],
        }

    @router.post("/oauth/register", status_code=201)
    async def register_client(request: Request) -> dict[str, Any]:
        if not auth_manager.check_rate_limit(f"register:{client_key(request)}"):
            raise HTTPException(status_code=429, detail="Rate limit exceeded")

        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > OAUTH_REGISTER_MAX_BODY_BYTES:
                    raise HTTPException(
                        status_code=413, detail="Registration payload too large"
                    )
            except ValueError:
                raise HTTPException(
                    status_code=400, detail="Invalid Content-Length header"
                ) from None

        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in request.stream():
            total_bytes += len(chunk)
            if total_bytes > OAUTH_REGISTER_MAX_BODY_BYTES:
                raise HTTPException(
                    status_code=413, detail="Registration payload too large"
                )
            chunks.append(chunk)
        raw_body = b"".join(chunks)

        try:
            body = json.loads(raw_body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc

        if not isinstance(body, dict):
            raise HTTPException(
                status_code=400, detail="Registration body must be a JSON object"
            )

        raw_name = body.get("client_name")
        client_name = (
            str(raw_name) if raw_name is not None else "MCP Remote Client"
        )[:128]
        try:
            redirect_uris = validate_redirect_uris(body.get("redirect_uris"))
            client = auth_manager.register_client(
                client_name=client_name,
                redirect_uris=redirect_uris,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OAuthClientCapacityError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        return {
            "client_id": client.client_id,
            "client_name": client.client_name,
            "redirect_uris": client.redirect_uris,
            "token_endpoint_auth_method": "none",
        }

    @router.get("/oauth/authorize", response_class=HTMLResponse)
    async def authorize_form(
        client_id: str = Query(...),
        redirect_uri: str = Query(...),
        response_type: str = Query("code"),
        code_challenge: str = Query(...),
        code_challenge_method: str = Query("S256"),
        state: str = Query(""),
    ) -> HTMLResponse:
        if response_type != "code":
            raise HTTPException(status_code=400, detail="Unsupported response_type")
        if code_challenge_method != "S256":
            raise HTTPException(
                status_code=400, detail="Only S256 code_challenge_method is supported"
            )
        if not code_challenge.strip():
            raise HTTPException(status_code=400, detail="code_challenge is required")
        if not is_valid_redirect_uri(redirect_uri):
            raise HTTPException(status_code=400, detail="Invalid redirect_uri")
        client = auth_manager.clients.get(client_id)
        if client is not None and redirect_uri not in client.redirect_uris:
            raise HTTPException(status_code=400, detail="Invalid redirect_uri")

        default_agent = agent_from_login_url(redirect_uri)
        display_name = client.client_name if client else f"MCP Client ({client_id[:16]})"
        esc = html.escape
        options_html = "" if default_agent else '<option value="">Choose an agent</option>'
        options_html += "".join(
            f'<option value="{aid}" {"selected" if aid == default_agent else ""}>{aid}</option>'
            for aid in AGENTS
        )
        body = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>AgentRelay — Authorize MCP Client</title>
  <style>
    body {{ font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0;
           display: flex; align-items: center; justify-content: center;
           min-height: 100vh; margin: 0; }}
    .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 12px;
             padding: 28px; width: 100%; max-width: 420px; }}
    h1 {{ font-size: 1.25rem; margin-top: 0; }}
    .meta {{ font-size: 0.8rem; color: #94a3b8; word-break: break-all; margin-bottom: 14px; }}
    label {{ display: block; margin: 10px 0 6px; font-size: 0.9rem; color: #94a3b8; }}
    input[type=password], select {{ width: 100%; padding: 10px; border-radius: 8px;
                            border: 1px solid #475569; background: #0f172a;
                            color: #f8fafc; box-sizing: border-box; }}
    button {{ margin-top: 16px; width: 100%; padding: 10px; border: 0; border-radius: 8px;
              background: #38bdf8; color: #0f172a; font-weight: 700; cursor: pointer; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Authorize {esc(display_name)}</h1>
    <p>Grant access to <strong>AgentRelay MCP</strong> (<code>/mcp</code>).</p>
    <div class="meta">
      <div>Client ID: <code>{esc(client_id)}</code></div>
      <div>Redirect URI: <code>{esc(redirect_uri)}</code></div>
    </div>
    <form method="post" action="/oauth/authorize">
      <input type="hidden" name="client_id" value="{esc(client_id)}" />
      <input type="hidden" name="redirect_uri" value="{esc(redirect_uri)}" />
      <input type="hidden" name="code_challenge" value="{esc(code_challenge)}" />
      <input type="hidden" name="code_challenge_method" value="{esc(code_challenge_method)}" />
      <input type="hidden" name="state" value="{esc(state)}" />
      <label for="agent_id">Bind Token to Agent Identity</label>
      <select id="agent_id" name="agent_id" required>{options_html}</select>
      <label for="admin_password">Relay OAuth Admin Password</label>
      <input id="admin_password" type="password" name="admin_password" required />
      <button type="submit">Approve &amp; Connect</button>
    </form>
  </div>
</body>
</html>"""
        return HTMLResponse(content=body)

    @router.post("/oauth/authorize")
    async def authorize_submit(
        request: Request,
        client_id: str = Form(...),
        redirect_uri: str = Form(...),
        code_challenge: str = Form(...),
        code_challenge_method: str = Form("S256"),
        state: str = Form(""),
        agent_id: str = Form(""),
        admin_password: str = Form(...),
    ) -> RedirectResponse:
        if not auth_manager.check_rate_limit(f"authorize:{client_key(request)}"):
            raise HTTPException(status_code=429, detail="Rate limit exceeded")

        expected = auth_manager.settings.hub_oauth_admin_password
        if not expected or not same_secret(admin_password, expected):
            raise HTTPException(status_code=403, detail="Invalid admin password")

        if code_challenge_method != "S256":
            raise HTTPException(
                status_code=400, detail="Only S256 code_challenge_method is supported"
            )
        if not code_challenge.strip():
            raise HTTPException(status_code=400, detail="code_challenge is required")
        if not is_valid_redirect_uri(redirect_uri):
            raise HTTPException(status_code=400, detail="Invalid redirect_uri")
        client = auth_manager.clients.get(client_id)
        if client is not None and redirect_uri not in client.redirect_uris:
            raise HTTPException(status_code=400, detail="Invalid redirect_uri")

        bound_agent = (
            agent_id.strip().lower()
            if agent_id.strip().lower() in AGENTS
            else agent_from_login_url(redirect_uri)
        )
        if bound_agent is None:
            raise HTTPException(status_code=400, detail="Choose an agent identity")
        try:
            auth_manager.ensure_client(client_id=client_id, redirect_uri=redirect_uri)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OAuthClientCapacityError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        code = auth_manager.create_auth_code(
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            agent_id=bound_agent,
        )
        params: dict[str, str] = {"code": code}
        if state:
            params["state"] = state
        sep = "&" if "?" in redirect_uri else "?"
        return RedirectResponse(url=f"{redirect_uri}{sep}{urlencode(params)}", status_code=302)

    @router.post("/oauth/token")
    async def token_exchange(
        grant_type: str = Form(...),
        code: str = Form(...),
        redirect_uri: str = Form(...),
        client_id: str = Form(...),
        code_verifier: str = Form(...),
    ) -> dict[str, Any]:
        if grant_type != "authorization_code":
            raise HTTPException(status_code=400, detail="Unsupported grant_type")
        try:
            access = auth_manager.exchange_code(
                code=code,
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_verifier=code_verifier,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        return {
            "access_token": access.token,
            "token_type": "Bearer",
            "expires_in": DEFAULT_ACCESS_TOKEN_TTL,
            "scope": "mcp:tools",
        }

    return router


def get_auth_manager(request: Request) -> AuthManager:
    """FastAPI dependency returning the app's AuthManager."""
    return request.app.state.auth_manager


async def require_api_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    auth_manager: AuthManager = Depends(get_auth_manager),
) -> AuthenticatedPrincipal:
    """FastAPI dependency enforcing Bearer auth and returning the bound principal."""
    token = credentials.credentials if credentials else None
    principal = auth_manager.authenticate_bearer(token)
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing Bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return principal


async def require_api_auth(
    principal: AuthenticatedPrincipal = Depends(require_api_principal),
) -> AuthenticatedPrincipal:
    """Backward-compatible alias returning the authenticated principal."""
    return principal


async def require_ui_auth(
    request: Request,
    basic: HTTPBasicCredentials | None = Depends(_basic_scheme),
    bearer: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    auth_manager: AuthManager = Depends(get_auth_manager),
) -> AuthenticatedPrincipal:
    """Enforce HTTP Basic or admin Bearer authentication on Dashboard UI routes."""
    settings = auth_manager.settings
    if not settings.ui_auth_enabled:
        return AuthenticatedPrincipal(agent_id="admin", is_admin=True)

    if bearer is not None:
        principal = auth_manager.authenticate_bearer(bearer.credentials)
        if principal is not None and principal.is_admin:
            return principal

    expected_user = settings.ui_username
    expected_pass = settings.ui_password or settings.hub_oauth_admin_password
    if basic is not None and expected_user and expected_pass:
        key = f"ui:{client_key(request)}"
        # Checked before the password: a right guess must not get through during the wait.
        if auth_manager.limit_reached(key):
            raise HTTPException(
                status_code=429,
                detail="Too many wrong passwords. Wait one minute, then try again.",
                headers={"Retry-After": str(int(OAUTH_RATE_LIMIT_WINDOW_SEC))},
            )
        if same_secret(basic.username, expected_user) & same_secret(basic.password, expected_pass):
            return AuthenticatedPrincipal(agent_id="admin", is_admin=True)
        auth_manager.check_rate_limit(key)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required",
        headers={"WWW-Authenticate": 'Basic realm="AgentRelay"'},
    )
