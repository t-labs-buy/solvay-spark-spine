"""Integration settings an Admin edits on the Admin page, kept in Postgres.

One row per A2A connection (backend/integrations/a2a_agents.py), named by the
connection's id: its plain settings as JSON, and at most one secret,
encrypted. For the one connection that can also be set in .env
(`knowledge_agent`), a row overrides the environment field by field, so an
Admin can take over one field at a time.

The secret is encrypted with Fernet (AES-128-CBC with an HMAC) under a key
derived from SETTINGS_SECRET_KEY, or else AUTH_SECRET / APP_SECRET. Without
one of those set there is no stable key -- sessions.py falls back to a random
one per process -- so the page refuses to store a secret rather than store
one it could not read after a restart. The secret is never sent back to the
browser: the page learns only whether one is set.

Reading never writes. The table is created on the first save, so a process
(or a test) that only reads settings never alters the database it points at.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import time

from cryptography.fernet import Fernet, InvalidToken

log = logging.getLogger(__name__)

TABLE = "integration_settings"
CACHE_SECONDS = 15

_cache: dict[str, tuple[float, dict, str | None, dict]] = {}
_lock = threading.Lock()


def _key_material() -> str:
    return (os.environ.get("SETTINGS_SECRET_KEY") or os.environ.get("AUTH_SECRET")
            or os.environ.get("APP_SECRET") or "").strip()


def can_store_secret() -> bool:
    return bool(_key_material())


def _fernet() -> Fernet:
    material = _key_material()
    if not material:
        raise ValueError("Set SETTINGS_SECRET_KEY (or AUTH_SECRET) before storing a secret here: "
                         "without a fixed key it could not be read after a restart.")
    digest = hashlib.sha256(b"spark-integration-settings|" + material.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _connect():
    from backend.auth import store

    return store.connect()


def forget() -> None:
    with _lock:
        _cache.clear()


def load(name: str) -> tuple[dict, str | None, dict]:
    """(values, secret or None, meta {updated_at, updated_by, secret_unreadable}).
    Empty when there is no row, no table or no database: the environment
    then decides everything."""
    now = time.time()
    with _lock:
        hit = _cache.get(name)
        if hit and hit[0] > now:
            return hit[1], hit[2], hit[3]
    values: dict = {}
    secret: str | None = None
    meta: dict = {}
    try:
        conn = _connect()
        if conn.execute("SELECT to_regclass(%s)", (TABLE,)).fetchone()[0]:
            row = conn.execute(f"SELECT settings, secret, updated_at, updated_by FROM {TABLE}"
                               " WHERE name = %s", (name,)).fetchone()
            if row:
                values = row[0] if isinstance(row[0], dict) else json.loads(row[0] or "{}")
                meta = {"updated_at": row[2].isoformat() if row[2] else None,
                        "updated_by": row[3] or ""}
                if row[1]:
                    try:
                        secret = _fernet().decrypt(row[1].encode()).decode()
                    except (InvalidToken, ValueError):
                        meta["secret_unreadable"] = True
                        log.error("The stored %s secret cannot be decrypted: the settings key "
                                  "changed. Enter the secret again on the Admin page.", name)
        conn.commit()
    except Exception as exc:  # no database: fall back to the environment
        log.debug("integration settings unavailable: %s", exc)
    with _lock:
        _cache[name] = (now + CACHE_SECONDS, values, secret, meta)
    return values, secret, meta


def names() -> list[str]:
    """Every stored row's name, in order. [] without a table or a database."""
    now = time.time()
    with _lock:
        hit = _cache.get("\0names")
        if hit and hit[0] > now:
            return list(hit[1]["names"])
    out: list[str] = []
    try:
        conn = _connect()
        if conn.execute("SELECT to_regclass(%s)", (TABLE,)).fetchone()[0]:
            out = [r[0] for r in conn.execute(
                f"SELECT name FROM {TABLE} ORDER BY name").fetchall()]
    except Exception as exc:
        log.debug("integration settings unavailable: %s", exc)
    with _lock:
        _cache["\0names"] = (now + CACHE_SECONDS, {"names": out}, None, {})
    return out


def delete(name: str) -> bool:
    conn = _connect()
    if not conn.execute("SELECT to_regclass(%s)", (TABLE,)).fetchone()[0]:
        return False
    gone = conn.execute(f"DELETE FROM {TABLE} WHERE name = %s", (name,)).rowcount
    forget()
    return bool(gone)


KEEP = object()


def save(name: str, values: dict, secret=KEEP, by: str = "") -> None:
    """Replace the row's settings. `secret`: KEEP leaves it, None clears it,
    a string replaces it."""
    conn = _connect()
    with conn.transaction():
        conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE} (
                            name       text PRIMARY KEY,
                            settings   jsonb NOT NULL DEFAULT '{{}}'::jsonb,
                            secret     text,
                            updated_at timestamptz NOT NULL DEFAULT now(),
                            updated_by text NOT NULL DEFAULT '')""")
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS"
                     " created_at timestamptz NOT NULL DEFAULT now()")
        conn.execute(f"INSERT INTO {TABLE} (name) VALUES (%s) ON CONFLICT (name) DO NOTHING", (name,))
        conn.execute(f"UPDATE {TABLE} SET settings = %s, updated_at = now(), updated_by = %s"
                     " WHERE name = %s", (json.dumps(values), by, name))
        if secret is not KEEP:
            token = _fernet().encrypt(secret.encode()).decode() if secret else None
            conn.execute(f"UPDATE {TABLE} SET secret = %s WHERE name = %s", (token, name))
    forget()
