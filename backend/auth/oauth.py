"""This application as its own small OAuth server, for agents that call ours.

An app on SAP BTP (or any A2A client) calls the Fit-Gap Copilot and the
Evidence Agent with a bearer token. It gets that token here, from
`POST /a2a/token`, with the standard OAuth 2.0 client-credentials grant
(RFC 6749 section 4.4): it sends a client ID and secret, and gets back a
short-lived access token. A BTP Destination does this on its own with the
authentication type `OAuth2ClientCredentials`, its Token Service URL set to
our `/a2a/token`. No XSUAA instance is involved.

The client ID and secret are a **connection key**, made by an Admin on
Admin › Integrations. Each key names the agents it may call (AGENTS), so one
caller can be given the Evidence Agent without the Fit-Gap Copilot. A key can
be switched off, given a new secret or deleted; either of the last two ends
every token issued under it at once.

What is stored, and why it is safe to store:

  * the secret only as a scrypt hash (backend/auth/passwords.py), like an
    account's password: the page shows it once, when it is made;
  * each access token only as a SHA-256 hash. A token is 256 random bits, so
    a fast hash is enough -- nobody can guess one to match -- and a stolen
    table hands out no working tokens.

Tokens are opaque random strings rather than signed JWTs. Checking one is a
lookup, which is what lets a deleted key or a switched-off agent take effect
on the very next request instead of when the token runs out.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field

from backend.auth import passwords, store

log = logging.getLogger(__name__)

# The agents a key can be allowed to call, by the scope name a caller may ask
# for. The scope names are what the Agent Cards list.
AGENTS: dict[str, str] = {"fitgap": "Fit-Gap Copilot", "evidence": "Evidence Agent"}

CLIENT_PREFIX = "spark-"
# How long a cached token check is trusted in this process. A deleted key is
# also dropped from the cache at once in the process that deleted it.
CHECK_CACHE_SECONDS = 15

_ready: set[str] = set()
_ready_lock = threading.Lock()


def token_seconds() -> int:
    return max(60, int(os.environ.get("A2A_TOKEN_SECONDS", "3600")))


class OAuthError(Exception):
    """An OAuth 2.0 error response (RFC 6749 section 5.2)."""

    def __init__(self, error: str, description: str, status: int = 400):
        super().__init__(description)
        self.error, self.description, self.status = error, description, status


class ClientError(ValueError):
    """A request about keys that the Admin page should show as it is."""


# --- schema ---------------------------------------------------------------------

def _schema(conn) -> None:
    key = store.database_url()
    if key in _ready:
        return
    with _ready_lock:
        if key in _ready:
            return
        with conn.transaction():
            conn.execute("""
                CREATE TABLE IF NOT EXISTS a2a_clients (
                    client_id    text PRIMARY KEY,
                    name         text NOT NULL,
                    secret_hash  text NOT NULL,
                    agents       text[] NOT NULL DEFAULT '{}',
                    active       boolean NOT NULL DEFAULT true,
                    created_at   timestamptz NOT NULL DEFAULT now(),
                    created_by   text NOT NULL DEFAULT '',
                    last_used_at timestamptz
                )""")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS a2a_tokens (
                    token_hash text PRIMARY KEY,
                    client_id  text NOT NULL REFERENCES a2a_clients (client_id) ON DELETE CASCADE,
                    agents     text[] NOT NULL,
                    expires_at timestamptz NOT NULL
                )""")
            conn.execute("CREATE INDEX IF NOT EXISTS a2a_tokens_expiry_idx ON a2a_tokens (expires_at)")
        _ready.add(key)


def _conn():
    conn = store.connect()
    _schema(conn)
    return conn


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _row(r) -> dict:
    return {"client_id": r[0], "name": r[1], "agents": list(r[2] or []), "active": bool(r[3]),
            "created_at": r[4].isoformat() if r[4] else None, "created_by": r[5] or "",
            "last_used_at": r[6].isoformat() if r[6] else None}


_COLUMNS = "client_id, name, agents, active, created_at, created_by, last_used_at"


def _check_agents(agents: list[str]) -> list[str]:
    out = sorted({a.strip() for a in agents if a and a.strip()})
    unknown = [a for a in out if a not in AGENTS]
    if unknown:
        raise ClientError(f"unknown agent {unknown[0]!r}; expected one of {sorted(AGENTS)}")
    if not out:
        raise ClientError("tick at least one agent the key may call")
    return out


def _check_name(name: str) -> str:
    name = " ".join((name or "").split())
    if not name:
        raise ClientError("give the key a name, such as the calling app's")
    if len(name) > 100:
        raise ClientError("the name is longer than 100 characters")
    return name


# --- keys (Admin › Integrations) ----------------------------------------------------

def _exists() -> bool:
    """Whether the tables are there. Reading never creates them, so a page
    that only lists keys leaves a database without any untouched."""
    if store.database_url() in _ready:
        return True
    return store.connect().execute("SELECT to_regclass('a2a_clients')").fetchone()[0] is not None


def list_clients() -> list[dict]:
    if not _exists():
        return []
    rows = _conn().execute(f"SELECT {_COLUMNS} FROM a2a_clients ORDER BY created_at").fetchall()
    return [_row(r) for r in rows]


def get_client(client_id: str) -> dict | None:
    if not _exists():
        return None
    r = _conn().execute(f"SELECT {_COLUMNS} FROM a2a_clients WHERE client_id = %s",
                        (client_id,)).fetchone()
    return _row(r) if r else None


def create_client(name: str, agents: list[str], by: str = "") -> tuple[dict, str]:
    """A new key: (the key, its secret). The secret is not kept and cannot be
    shown again."""
    name, agents = _check_name(name), _check_agents(agents)
    client_id = CLIENT_PREFIX + secrets.token_hex(6)
    secret = secrets.token_urlsafe(32)
    conn = _conn()
    conn.execute("INSERT INTO a2a_clients (client_id, name, secret_hash, agents, created_by)"
                 " VALUES (%s, %s, %s, %s, %s)",
                 (client_id, name, passwords.hash_password(secret), agents, by))
    return get_client(client_id), secret


def update_client(client_id: str, *, name: str | None = None, agents: list[str] | None = None,
                  active: bool | None = None) -> dict:
    sets, args = [], []
    if name is not None:
        sets.append("name = %s"), args.append(_check_name(name))
    if agents is not None:
        sets.append("agents = %s"), args.append(_check_agents(agents))
    if active is not None:
        sets.append("active = %s"), args.append(active)
    conn = _conn()
    with conn.transaction():
        if sets:
            n = conn.execute(f"UPDATE a2a_clients SET {', '.join(sets)} WHERE client_id = %s",
                             (*args, client_id)).rowcount
            if not n:
                raise LookupError(client_id)
        if agents is not None:
            # A token never carries more than its key now allows.
            conn.execute("UPDATE a2a_tokens SET agents = ARRAY(SELECT unnest(agents)"
                         " INTERSECT SELECT unnest(%s::text[])) WHERE client_id = %s",
                         (args[sets.index("agents = %s")], client_id))
        if active is False:
            conn.execute("DELETE FROM a2a_tokens WHERE client_id = %s", (client_id,))
    forget()
    found = get_client(client_id)
    if found is None:
        raise LookupError(client_id)
    return found


def new_secret(client_id: str) -> tuple[dict, str]:
    """Replace a key's secret. Tokens issued under the old one end now."""
    secret = secrets.token_urlsafe(32)
    conn = _conn()
    with conn.transaction():
        n = conn.execute("UPDATE a2a_clients SET secret_hash = %s WHERE client_id = %s",
                         (passwords.hash_password(secret), client_id)).rowcount
        if not n:
            raise LookupError(client_id)
        conn.execute("DELETE FROM a2a_tokens WHERE client_id = %s", (client_id,))
    forget()
    return get_client(client_id), secret


def delete_client(client_id: str) -> None:
    n = _conn().execute("DELETE FROM a2a_clients WHERE client_id = %s", (client_id,)).rowcount
    forget()
    if not n:
        raise LookupError(client_id)


# --- the token endpoint ---------------------------------------------------------------

_failures: dict[str, list[float]] = {}
_failures_lock = threading.Lock()
MAX_FAILURES_PER_MINUTE = 10


def _slow_down(key: str) -> bool:
    now = time.monotonic()
    with _failures_lock:
        recent = [t for t in _failures.get(key, []) if now - t < 60]
        _failures[key] = recent
        return len(recent) >= MAX_FAILURES_PER_MINUTE


def _failed(key: str) -> None:
    with _failures_lock:
        _failures.setdefault(key, []).append(time.monotonic())
        if len(_failures) > 10_000:
            _failures.clear()


def issue_token(client_id: str, secret: str, scope: str = "", live: set[str] | None = None) -> dict:
    """The token response for a client-credentials request, or OAuthError.

    `scope` may name some of the key's agents, space-separated; empty asks
    for all of them. `live` is the set of agents switched on: a token is only
    worth issuing for an agent that would accept it."""
    client_id = (client_id or "").strip()
    if not client_id or not secret:
        raise OAuthError("invalid_client", "Send the client ID and secret.", 401)
    if _slow_down(client_id):
        raise OAuthError("invalid_client", "Too many failed attempts; wait a minute.", 401)
    if not _exists():
        passwords.verify_password(secret, passwords.DUMMY_HASH)
        raise OAuthError("invalid_client", "The client ID or secret is not valid.", 401)
    conn = _conn()
    r = conn.execute("SELECT secret_hash, agents, active FROM a2a_clients WHERE client_id = %s",
                     (client_id,)).fetchone()
    stored = r[0] if r else passwords.DUMMY_HASH
    if not passwords.verify_password(secret, stored) or r is None or not r[2]:
        _failed(client_id)
        log.warning("A2A token refused for client %s: %s", client_id,
                    "unknown client" if r is None else "switched off" if not r[2] else "wrong secret")
        raise OAuthError("invalid_client", "The client ID or secret is not valid.", 401)
    allowed = set(r[1] or [])
    asked = set(re.split(r"[\s,]+", scope.strip())) - {""} if scope else set()
    if asked - set(AGENTS):
        raise OAuthError("invalid_scope", f"Unknown scope {sorted(asked - set(AGENTS))[0]!r}; "
                         f"the scopes are {' '.join(sorted(AGENTS))}.")
    if asked - allowed:
        raise OAuthError("invalid_scope", f"This key may not call {sorted(asked - allowed)[0]!r}.")
    agents = sorted(asked or allowed)
    if live is not None:
        agents = [a for a in agents if a in live]
        if not agents:
            raise OAuthError("invalid_scope", "None of the agents this key may call is switched on.")
    token = secrets.token_urlsafe(32)
    life = token_seconds()
    with conn.transaction():
        conn.execute("DELETE FROM a2a_tokens WHERE expires_at < now()")
        conn.execute("INSERT INTO a2a_tokens (token_hash, client_id, agents, expires_at)"
                     " VALUES (%s, %s, %s, now() + make_interval(secs => %s))",
                     (_hash_token(token), client_id, agents, life))
        conn.execute("UPDATE a2a_clients SET last_used_at = now() WHERE client_id = %s", (client_id,))
    return {"access_token": token, "token_type": "Bearer", "expires_in": life,
            "scope": " ".join(agents)}


# --- checking a token -----------------------------------------------------------------

@dataclass
class Grant:
    client_id: str
    name: str
    agents: set[str] = field(default_factory=set)


_checked: dict[str, tuple[float, Grant | None]] = {}
_checked_lock = threading.Lock()


def forget() -> None:
    with _checked_lock:
        _checked.clear()


def check_token(token: str) -> Grant | None:
    """What a bearer token may do, or None if it is unknown, expired, or its
    key is switched off or gone."""
    if not token or len(token) > 200:
        return None
    key = _hash_token(token)
    now = time.monotonic()
    with _checked_lock:
        hit = _checked.get(key)
        if hit and now - hit[0] < CHECK_CACHE_SECONDS:
            return hit[1]
    if not _exists():
        return None
    r = _conn().execute(
        "SELECT t.client_id, c.name, t.agents FROM a2a_tokens t"
        " JOIN a2a_clients c USING (client_id)"
        " WHERE t.token_hash = %s AND t.expires_at > now() AND c.active", (key,)).fetchone()
    grant = Grant(r[0], r[1], set(r[2] or [])) if r else None
    with _checked_lock:
        if len(_checked) > 10_000:
            _checked.clear()
        _checked[key] = (now, grant)
    return grant


__all__ = ["AGENTS", "OAuthError", "ClientError", "Grant", "list_clients", "get_client",
           "create_client", "update_client", "new_secret", "delete_client", "issue_token",
           "check_token", "forget", "token_seconds"]
