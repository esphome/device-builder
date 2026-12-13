"""Authentication helpers — session store, rate limiter, REST middleware."""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web

from ..constants import HA_SUPERVISOR_IP
from .json import dumps, loads_mapping_or_warn
from .origin import host_in_allowlist, request_origin_allowed
from .storage import Store

if TYPE_CHECKING:
    from .storage import ShutdownRegister

_LOGGER = logging.getLogger(__name__)

_SESSIONS_FILENAME = ".device-builder-sessions.json"
_TOKEN_TTL_SECONDS = 30 * 24 * 3600  # 30 days, sliding
_TOKEN_BYTES = 32  # 256 bits of entropy
# Re-persist a refreshed session at most once per hour to avoid disk churn
# (e.g. on SD-card backed Home Assistant installs).
_PERSIST_DEBOUNCE_SECONDS = 3600

# 10 failed attempts in 5 minutes locks the IP for 5 minutes.
_RATE_LIMIT_MAX_ATTEMPTS = 10
_RATE_LIMIT_WINDOW_SECONDS = 5 * 60
_RATE_LIMIT_LOCKOUT_SECONDS = 5 * 60
_RATE_LIMIT_PRUNE_INTERVAL = 60


# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------


def hash_password(password: str) -> bytes:
    """Hash a password into a fixed-size digest for constant-time comparison."""
    # SHA-256 is sufficient because the digest is only compared against a
    # single in-memory value via hmac.compare_digest — never persisted.
    return hashlib.sha256(password.encode("utf-8")).digest()


# ---------------------------------------------------------------------------
# Session store
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Session:
    """A persisted authentication session."""

    token: str
    created_at: float
    last_used_at: float
    expires_at: float

    def is_expired(self, now: float | None = None) -> bool:
        """Return True if the session has passed its expiry timestamp."""
        return (now if now is not None else time.time()) >= self.expires_at


def _encode(sessions: dict[str, Session]) -> bytes:
    return dumps({"sessions": [asdict(s) for s in sessions.values()]})


def _decode(raw: bytes) -> dict[str, Session]:
    obj = loads_mapping_or_warn(raw, label="sessions store")
    entries = [] if obj is None else obj.get("sessions", [])
    if not isinstance(entries, list):
        _LOGGER.warning("sessions store: non-list sessions field, starting empty")
        return {}
    sessions: dict[str, Session] = {}
    skipped = 0
    now = time.time()
    for entry in entries:
        try:
            session = Session(**entry)
            if not session.is_expired(now):
                sessions[session.token] = session
        except (TypeError, ValueError):
            # Unexpected fields, non-numeric timestamps or an unhashable
            # token: one corrupt row must not take down the whole store.
            skipped += 1
    if skipped:
        _LOGGER.warning("sessions store: dropped %d unreadable rows", skipped)
    return sessions


class SessionStore:
    """RAM-canonical session tokens with a sliding TTL; writes go through a ``Store``."""

    def __init__(
        self,
        config_dir: Path,
        *,
        shutdown_register: ShutdownRegister,
        ttl_seconds: int = _TOKEN_TTL_SECONDS,
    ) -> None:
        self._ttl = ttl_seconds
        self._sessions: dict[str, Session] = {}
        # Tracks the ``expires_at`` that was last written to disk per token,
        # so ``validate`` can debounce re-persists when the sliding window
        # only nudges the expiry forward by a small amount.
        self._persisted_expires: dict[str, float] = {}
        self._store: Store[dict[str, Session]] = Store(
            config_dir / _SESSIONS_FILENAME,
            encoder=_encode,
            decoder=_decode,
            shutdown_register=shutdown_register,
            name="sessions",
        )

    async def async_load(self) -> None:
        """Seed RAM from disk; an unreadable file warns and starts fresh."""
        try:
            loaded = await self._store.async_load()
        except OSError as err:
            _LOGGER.warning("Could not read sessions file (%s); starting fresh", err)
            return
        if loaded is not None:
            self._sessions = loaded
            self._persisted_expires = {t: s.expires_at for t, s in loaded.items()}

    async def create(self) -> Session:
        """Mint a new session; its write is attempted before it is returned, a failure logged."""
        now = time.time()
        session = Session(
            token=secrets.token_urlsafe(_TOKEN_BYTES),
            created_at=now,
            last_used_at=now,
            expires_at=now + self._ttl,
        )
        self._sessions[session.token] = session
        self._persisted_expires[session.token] = session.expires_at
        await self._save_now()
        return session

    async def validate(self, token: str) -> Session | None:
        """
        Look up *token*, refresh its expiry on success, return the session.

        Returns ``None`` if the token is unknown or has expired. The refreshed
        expiry is persisted at most hourly per token, deferred off the reply.
        """
        if not token:
            return None
        session = self._sessions.get(token)
        if session is None:
            return None
        now = time.time()
        if session.is_expired(now):
            del self._sessions[token]
            self._persisted_expires.pop(token, None)
            self._schedule_save()
            return None
        session = replace(session, last_used_at=now, expires_at=now + self._ttl)
        self._sessions[token] = session
        if (
            session.expires_at - self._persisted_expires.get(token, 0.0)
            >= _PERSIST_DEBOUNCE_SECONDS
        ):
            self._persisted_expires[token] = session.expires_at
            self._schedule_save()
        return session

    async def revoke(self, token: str) -> None:
        """Drop *token*; its write is attempted before returning, a failure logged."""
        if self._sessions.pop(token, None) is not None:
            self._persisted_expires.pop(token, None)
            await self._save_now()

    async def revoke_all(self) -> None:
        """Drop every active session; the write is attempted before returning."""
        self._sessions.clear()
        self._persisted_expires.clear()
        await self._save_now()

    @property
    def active_count(self) -> int:
        """Number of currently valid sessions in the store."""
        return len(self._sessions)

    def _schedule_save(self) -> None:
        self._store.async_delay_save(self._snapshot)

    async def _save_now(self) -> None:
        self._schedule_save()
        await self._store.async_save_now()

    def _snapshot(self) -> dict[str, Session]:
        return dict(self._sessions)


# ---------------------------------------------------------------------------
# Rate limiter
# ---------------------------------------------------------------------------


class RateLimiter:
    """
    Per-IP sliding-window rate limiter for login attempts.

    Once an IP exceeds ``max_attempts`` failures within
    ``window_seconds``, it is locked out for ``lockout_seconds``.
    A successful login should call ``clear`` to drop the IP's
    history immediately.
    """

    def __init__(
        self,
        max_attempts: int = _RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds: float = _RATE_LIMIT_WINDOW_SECONDS,
        lockout_seconds: float = _RATE_LIMIT_LOCKOUT_SECONDS,
    ) -> None:
        self._max = max_attempts
        self._window = window_seconds
        self._lockout = lockout_seconds
        # monotonic clock — wall-clock jumps must not extend or shorten lockouts
        self._attempts: dict[str, deque[float]] = {}
        self._lockouts: dict[str, float] = {}
        self._last_prune: float = 0.0

    def remaining_lockout(self, ip: str) -> float:
        """Seconds until *ip* is unlocked, or ``0`` if it isn't locked."""
        now = time.monotonic()
        unlock_at = self._lockouts.get(ip)
        if unlock_at is None:
            return 0.0
        remaining = unlock_at - now
        if remaining <= 0:
            del self._lockouts[ip]
            self._attempts.pop(ip, None)
            return 0.0
        return remaining

    def record_failure(self, ip: str) -> None:
        """Record a failed attempt for *ip*, triggering a lockout at the threshold."""
        now = time.monotonic()
        self._maybe_prune(now)
        cutoff = now - self._window
        attempts = self._attempts.setdefault(ip, deque())
        while attempts and attempts[0] < cutoff:
            attempts.popleft()
        attempts.append(now)
        if len(attempts) >= self._max:
            self._lockouts[ip] = now + self._lockout
            _LOGGER.warning(
                "Rate limit triggered for %s (%d failed attempts in %ds); locked for %ds",
                ip,
                len(attempts),
                int(self._window),
                int(self._lockout),
            )

    def clear(self, ip: str) -> None:
        """Drop *ip*'s failure history and any active lockout."""
        self._attempts.pop(ip, None)
        self._lockouts.pop(ip, None)

    def _maybe_prune(self, now: float) -> None:
        # Drop IPs whose attempts are all outside the window and that aren't
        # locked out. Without this, distributed probing can grow the dicts
        # unboundedly even though each individual IP is well below threshold.
        if now - self._last_prune < _RATE_LIMIT_PRUNE_INTERVAL:
            return
        self._last_prune = now
        cutoff = now - self._window
        stale = [
            ip
            for ip, attempts in self._attempts.items()
            if (not attempts or attempts[-1] < cutoff) and ip not in self._lockouts
        ]
        for ip in stale:
            self._attempts.pop(ip, None)


# ---------------------------------------------------------------------------
# Authorization header parsing
# ---------------------------------------------------------------------------


def extract_bearer_token(authorization: str) -> str | None:
    """Return the token from an ``Authorization: Bearer ...`` header, or None."""
    if not authorization:
        return None
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def parse_basic_auth(authorization: str) -> tuple[str, str] | None:
    """Decode an ``Authorization: Basic ...`` header into ``(username, password)``."""
    if not authorization:
        return None
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(parts[1].strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    if ":" not in decoded:
        return None
    username, password = decoded.split(":", 1)
    return username, password


# ---------------------------------------------------------------------------
# REST auth middleware
# ---------------------------------------------------------------------------

# /ws bypasses the gate because auth happens in-band on the WebSocket —
# browsers can't set Authorization headers on `new WebSocket(...)`.
# Frontend assets are public so the login page can load before login.
# /api/firmware/download and /api/devices/import_bundle bypass too because a
# plain navigation / fetch POST can't send a bearer header; each carries its own
# single-use capability token instead, minted over the authenticated WS (see
# firmware/download_token, devices/import_bundle_token) and validated by the
# handler — the token is the authorization.
# /version is public so the upstream Docker image's HEALTHCHECK
# (curl --fail .../version) keeps passing when a password is set; it
# exposes only the esphome version, matching the legacy dashboard.
# /apple-touch-icon* is public like /favicon.ico: Safari fetches these on
# every page load from its networking process, and WebKit shows its native
# Basic-auth sheet for a challenged icon fetch, covering the SPA login page.
# The SPA catch-all 404s the .png names; anything else there is the shell.
# The prefix is undelimited to cover the -precomposed/-NxN variants, so
# never register a gated route under /apple-touch-icon.
_PUBLIC_PATHS = frozenset(
    {
        "/",
        "/ws",
        "/favicon.ico",
        "/manifest.json",
        "/version",
        "/api/firmware/download",
        "/api/devices/import_bundle",
    }
)
_PUBLIC_PREFIXES = ("/assets/", "/boards/images/", "/apple-touch-icon")

# Content-hash segment in a frontend bundle filename (app.<hash>.js,
# chunks, vendors, .js.map / .js.LICENSE.txt sidecars). These load from the
# deploy root, not /assets/, so auth must let them through pre-login. Safe
# because no API/legacy route is content-addressed, so a hashed top-level
# path can never resolve to a sensitive endpoint.
HASHED_FILENAME_RE = re.compile(r"\.[a-f0-9]{8,}\.")


@web.middleware
async def auth_middleware(  # noqa: PLR0911
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """
    Gate REST endpoints by ``Authorization`` header.

    Accepts ``Bearer <token>`` (preferred) or ``Basic <user:pass>``.
    Returns ``401`` with a ``WWW-Authenticate`` challenge otherwise.
    """
    db = request.app["device_builder"]
    settings = db.settings

    if not settings.using_password:
        return await handler(request)

    if request.method == "OPTIONS":
        return await handler(request)

    path = request.path
    if (
        path in _PUBLIC_PATHS
        or any(path.startswith(p) for p in _PUBLIC_PREFIXES)
        or _is_public_hashed_asset(request.method, path)
    ):
        return await handler(request)

    header = request.headers.get("Authorization", "")
    ip = request.remote or "?"

    token = extract_bearer_token(header)
    if token and await db.auth.session_store.validate(token) is not None:
        return await handler(request)

    creds = parse_basic_auth(header)
    if creds is not None:
        if db.auth.rate_limiter.remaining_lockout(ip) > 0:
            return _unauthorized("Too many failed attempts; try again later")
        username, password = creds
        if settings.check_password(username, password):
            db.auth.rate_limiter.clear(ip)
            return await handler(request)
        db.auth.rate_limiter.record_failure(ip)

    return _unauthorized()


# Bounded so adversarial distinct paths can't grow it without limit; the
# legitimate working set (every top-level bundle/chunk/map/sidecar, GET+HEAD)
# is only a few dozen entries.
@lru_cache(maxsize=1024)
def _is_public_hashed_asset(method: str, path: str) -> bool:
    """Return True for a safe-method request to a top-level content-hashed bundle.

    ``path.count("/") == 1`` anchors to the deploy root so a deep-link
    asset (``/device/app.<hash>.js``) stays gated.
    """
    return (
        method in ("GET", "HEAD")
        and path.count("/") == 1
        and HASHED_FILENAME_RE.search(path) is not None
    )


def _unauthorized(message: str = "Authentication required") -> web.Response:
    return web.Response(
        status=401,
        text=message,
        headers={
            "WWW-Authenticate": 'Basic realm="ESPHome Device Builder", Bearer',
        },
    )


# ---------------------------------------------------------------------------
# Trusted HA Ingress site peer guard
# ---------------------------------------------------------------------------

# Source IPs allowed to reach the trusted (auth-bypassing) HA Ingress site:
# the supervisor (it proxies the already-authenticated browser request) and
# loopback (HA core's host-network ESPHome integration, plus the host). Mirrors
# the legacy add-on nginx ACL ``allow 127.0.0.1; allow 172.30.32.2; deny all``.
# The site skips auth, so the TCP peer is the only gate — a bridge add-on or
# LAN client reaching the bound address gets 403, not the dashboard.
_TRUSTED_INGRESS_PEERS = frozenset({"127.0.0.1", "::1", HA_SUPERVISOR_IP})


def reject_untrusted_browser_request(request: web.Request) -> web.Response | None:
    """403 a cross-origin browser request on a non-trusted site; ``None`` lets it through."""
    origin = request.headers.get("Origin")
    if not origin or request.app.get("trusted_site", False):
        return None
    trusted_domains = request.app["device_builder"].settings.trusted_domains
    if not request_origin_allowed(origin, request.host, trusted_domains):
        _LOGGER.debug("Rejecting cross-origin request: origin=%s host=%s", origin, request.host)
        return web.Response(status=403, text="Cross-origin connection rejected")
    if not host_in_allowlist(request.host, trusted_domains):
        _LOGGER.debug("Rejecting request: host not in trusted-domains: host=%s", request.host)
        return web.Response(status=403, text="Host not in trusted-domains allowlist")
    return None


@web.middleware
async def ingress_peer_guard(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Reject trusted-ingress requests whose TCP peer isn't loopback/supervisor.

    Applies regardless of ``--ingress-host`` — the bind address is
    configurable but the allowed peers are not.
    """
    peername = request.transport.get_extra_info("peername") if request.transport else None
    peer_ip = peername[0] if peername else None
    if peer_ip not in _TRUSTED_INGRESS_PEERS:
        # Logged so a misconfigured --ingress-host override (binds fine but
        # every request 403s) is diagnosable instead of silently failing.
        _LOGGER.debug("Ingress peer guard rejected non-trusted source %s", peer_ip)
        return web.Response(status=403, text="Forbidden")
    return await handler(request)
