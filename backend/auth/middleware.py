"""Who is asking, for every request, and a door for those who are nobody.

Pure ASGI, like RedactContactDetails, so a streamed run stays streamed.

For each HTTP request the session cookie is read and the account looked up;
the result -- a user dict or None -- goes into scope["state"]["user"], where
`request.state.user` and deps.current_user find it. Then:

  * `/api/*` with no user is answered 401, except the few routes that have to
    work signed out (EXEMPT);
  * a GET of one of the application's pages with no user is sent to /login,
    keeping the page as `next`. Demo Mode's pages do their own redirect, to
    the demo's sign-in page.

An account that must change its password (store.py) is signed in but held at
the door: `/api/*` answers 403 with code "password_change_required", except
the auth routes and the password change itself (PASSWORD_CHANGE_OPEN), and a
page is sent to /login, which asks for the new password. A check in the
browser alone would leave the API open to anyone holding the handed-over
password.

The account is looked up rather than trusted from the cookie, because the
cookie cannot say that the account was deactivated or its password reset since
it was issued. The lookup is cached for CACHE_SECONDS per account, and the
cache is cleared whenever an Admin changes an account (forget()), so in this
process a change applies on the next request.
"""

from __future__ import annotations

import json
import os
import threading
import time
from urllib.parse import quote

import anyio

from backend.auth import bearer
from backend.auth import sessions
from backend.auth import store
from backend.core import tracing

EXEMPT = frozenset({
    "/api/health",
    "/api/auth/login", "/api/auth/logout", "/api/auth/session",
    # Aliases the existing bundles call (app_login.py, demo_mode.py).
    "/api/app/login", "/api/app/logout", "/api/app/session",
    "/api/demo/login", "/api/demo/logout", "/api/demo/session",
})

# Where other agents call in over A2A: the Fit-Gap Copilot at /a2a/fitgap
# (backend/agents/rollout/a2a.py) and the Evidence Agent at /a2a/evidence
# (backend/agents/evidence/a2a.py). Only a bearer token is accepted under the
# prefix; see RequireUser._bearer. Three paths under it are public: the token
# endpoint, where a caller trades its connection key for a token
# (backend/auth/oauth.py), and each agent's card. The Copilot's first
# addresses still work for callers set up before /a2a/fitgap existed: its card
# at /.well-known/agent-card.json (outside the prefix, so public anyway) and
# its endpoint at /a2a itself.
A2A_PREFIX = "/a2a"
A2A_TOKEN_PATH = "/a2a/token"
CARD_SUFFIX = "/.well-known/agent-card.json"
FITGAP_PREFIX = "/a2a/fitgap"
FITGAP_CARD_PATH = FITGAP_PREFIX + CARD_SUFFIX
EVIDENCE_PREFIX = "/a2a/evidence"
EVIDENCE_CARD_PATH = EVIDENCE_PREFIX + CARD_SUFFIX
A2A_PUBLIC = frozenset({A2A_TOKEN_PATH, FITGAP_CARD_PATH, EVIDENCE_CARD_PATH})


def a2a_agent(path: str) -> str | None:
    """Which agent a path under the A2A prefix belongs to (an oauth.AGENTS
    key), or None when the path is not under it."""
    if path == EVIDENCE_PREFIX or path.startswith(EVIDENCE_PREFIX + "/"):
        return "evidence"
    # /a2a/fitgap, and the Copilot's first endpoint /a2a; anything else under
    # the prefix is the Copilot's too, so no path there escapes the token check.
    if path == A2A_PREFIX or path.startswith(A2A_PREFIX + "/"):
        return "fitgap"
    return None

# What an account that must change its password may still reach.
PASSWORD_CHANGE_OPEN = EXEMPT | {"/api/auth/password"}
PASSWORD_CHANGE_REQUIRED = "password_change_required"

CACHE_SECONDS = 30
_cache: dict[int, tuple[float, dict | None]] = {}
_cache_lock = threading.Lock()


def forget(uid: int | None = None) -> None:
    """Drop a cached account, or all of them."""
    with _cache_lock:
        if uid is None:
            _cache.clear()
        else:
            _cache.pop(uid, None)


def _load(uid: int) -> dict | None:
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(uid)
    if hit and now - hit[0] < CACHE_SECONDS:
        return hit[1]
    conn = store.connect()
    user = store.get_user(conn, uid)
    if user and user["active"]:
        store.touch_seen(conn, uid)
    with _cache_lock:
        _cache[uid] = (now, user)
    return user


def resolve(token: str | None) -> dict | None:
    """The signed-in account for a cookie value, or None. Blocking (it may
    query Postgres), so the middleware runs it on a worker thread."""
    claim = sessions.read_token(token)
    if claim is None:
        return None
    uid, version = claim
    user = _load(uid)
    if not user or not user["active"] or user["session_version"] != version:
        return None
    return user


def _cookie(scope) -> str | None:
    for k, v in scope.get("headers") or []:
        if k == b"cookie":
            for part in v.decode("latin-1").split(";"):
                name, _, value = part.strip().partition("=")
                if name == sessions.COOKIE:
                    return value.strip('"')
    return None


class RequireUser:
    def __init__(self, app, pages: set[str] | frozenset[str] = frozenset()):
        self.app = app
        self.pages = pages

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path in A2A_PUBLIC:
            # The token endpoint and a card: no cookie, no token, no user.
            scope.setdefault("state", {})["user"] = None
            await self.app(scope, receive, send)
            return
        agent = a2a_agent(path)
        if agent is not None:
            await self._bearer(scope, receive, send, agent)
            return
        token = _cookie(scope)
        user = await anyio.to_thread.run_sync(resolve, token) if token else None
        scope.setdefault("state", {})["user"] = user
        if user is not None:
            tracing.USER.set(user["username"])

        if user is None and path.startswith("/api/") and path not in EXEMPT:
            body = json.dumps({"detail": "Sign in first."}).encode()
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return

        held = user is not None and user["must_change_password"]
        if held and path.startswith("/api/") and path not in PASSWORD_CHANGE_OPEN:
            body = json.dumps({"detail": "Change your password first.",
                               "code": PASSWORD_CHANGE_REQUIRED}).encode()
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return

        if (user is None or held) and scope.get("method") == "GET" and path in self.pages:
            qs = scope.get("query_string", b"").decode("latin-1")
            target = path + (f"?{qs}" if qs else "")
            location = f"{sessions.LOGIN_PATH}?next={quote(target)}"
            await send({"type": "http.response.start", "status": 303,
                        "headers": [(b"location", location.encode("latin-1")),
                                    (b"content-length", b"0")]})
            await send({"type": "http.response.body", "body": b""})
            return

        await self.app(scope, receive, send)

    async def _bearer(self, scope, receive, send, agent: str):
        """An A2A endpoint: a bearer token that may call `agent`, or nothing. A session cookie is
        ignored here on purpose -- this door is for other agents, and a
        browser that happens to be signed in must not open it for a page on
        another site.

        The body's size is checked first, from Content-Length, before anything
        reads it: the JSON-RPC handler parses the whole body into memory, so
        the limit has to hold at the door. A body without a length (chunked)
        is refused for the same reason; the server holds a body to the length
        it declares."""
        headers = {k: v for k, v in scope.get("headers") or []}
        if scope.get("method") == "POST":
            raw_length = headers.get(b"content-length")
            if raw_length is None:
                await _reply(send, 411, "Send a Content-Length header.")
                return
            try:
                length = int(raw_length)
            except ValueError:
                await _reply(send, 400, "Content-Length is not a number.")
                return
            if length > a2a_body_limit():
                await _reply(send, 413, f"The request is larger than {a2a_body_limit() // (1024 * 1024)} MB.")
                return
        header = headers.get(b"authorization")
        outcome = await anyio.to_thread.run_sync(
            bearer.resolve, header.decode("latin-1") if header is not None else None, agent)
        if outcome.user is None:
            await _reply(send, 401, f"Unauthorized: {outcome.reason}.",
                         [(b"www-authenticate", b'Bearer realm="a2a"')])
            return
        caller = outcome.client or f"account:{outcome.user['id']}"
        wait = _a2a_rate.hit(caller)
        if wait:
            await _reply(send, 429, "Too many requests; slow down.",
                         [(b"retry-after", str(wait).encode())])
            return
        state = scope.setdefault("state", {})
        state["user"] = outcome.user
        state["a2a_client"] = caller
        tracing.USER.set(outcome.user["username"])
        await self.app(scope, receive, send)


def a2a_body_limit() -> int:
    """The largest A2A request accepted: the documents' own limit, as base64
    (a third larger), plus room for the rest of the message."""
    mb = float(os.environ.get("A2A_MAX_UPLOAD_MB", "50"))
    return int(mb * 1024 * 1024 * 4 / 3) + 2 * 1024 * 1024


class _Window:
    """Requests per caller in the last minute. In memory, like the rest of
    the run registry: the app is one process."""

    def __init__(self) -> None:
        self.hits: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def hit(self, key: str) -> int:
        """0 if this request may go ahead, else the seconds to wait."""
        limit = int(os.environ.get("A2A_MAX_REQUESTS_PER_MINUTE", "120"))
        now = time.monotonic()
        with self.lock:
            recent = [t for t in self.hits.get(key, []) if now - t < 60]
            if len(recent) >= limit:
                self.hits[key] = recent
                return max(1, int(60 - (now - recent[0])) + 1)
            recent.append(now)
            self.hits[key] = recent
            if len(self.hits) > 10_000:  # forget callers gone quiet
                for k in [k for k, v in self.hits.items() if not v or now - v[-1] > 60]:
                    del self.hits[k]
            return 0

    def clear(self) -> None:
        with self.lock:
            self.hits.clear()


_a2a_rate = _Window()


async def _reply(send, status: int, detail: str, extra: list | None = None) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()), *(extra or [])]})
    await send({"type": "http.response.body", "body": body})
