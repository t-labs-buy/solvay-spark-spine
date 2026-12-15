"""Who is asking, for a caller that brings a token instead of a cookie.

The A2A endpoints (the Fit-Gap Copilot at /a2a, the Evidence Agent at
/a2a/evidence) are called by other agents, not by a browser, so there is no
session cookie to read. Such a caller first gets a token from this
application's own token endpoint, `POST /a2a/token` (backend/auth/oauth.py),
with the client ID and secret of a connection key an Admin made, and sends it
as `Authorization: Bearer <token>`. This module checks that token and turns
it into one of this application's own accounts, so a run started over A2A is
owned, scoped and logged exactly like one started from the page.

What is checked:

  * that the token is one we issued, has not expired, and that its key is
    still there and switched on;
  * that the key may call the agent this request is for: a key made for the
    Evidence Agent alone is refused at /a2a.

Which account the token becomes: the service account named by
A2A_SERVICE_ACCOUNT (or on Admin › Integrations), for every key. An Admin
account is refused, and so is one that is inactive or waiting for a password
change. A token is a narrower credential than a password, and an Admin's
reach -- everyone's runs -- is wider than any caller of an agent needs.

What the caller is told is deliberately plain. A problem with the token
(unknown, expired, not for this agent) is said, because the caller can fix
it; anything to do with accounts is one sentence for every case. The precise
reason goes to the log.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from backend.auth import oauth, store
from backend.integrations import inbound

log = logging.getLogger(__name__)

NOT_ALLOWED = "the token's identity is not allowed to call this agent"
NO_TOKEN = "send a token from /a2a/token as 'Authorization: Bearer <token>'"
INVALID = "the token is not valid or has expired; get a new one from /a2a/token"


@dataclass
class Outcome:
    user: dict | None
    # Why the token was refused, for the 401 body. Never echoes the token and
    # never says anything about accounts beyond NOT_ALLOWED.
    reason: str = ""
    # The connection key the token was issued to, so limits are per calling
    # app and not only per account (every key shares the one service account).
    client: str = ""


def token_from_header(value: str | None) -> str | None:
    if not value:
        return None
    kind, _, token = value.strip().partition(" ")
    if kind.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _refuse(why: str, grant: oauth.Grant) -> Outcome:
    log.warning("A2A token refused: %s (key %s, %s)", why, grant.client_id, grant.name)
    return Outcome(None, NOT_ALLOWED)


def resolve(header: str | None, agent: str = "fitgap") -> Outcome:
    """The account for an Authorization header, at the endpoint of `agent`
    (a key of oauth.AGENTS). Blocking (it queries Postgres), so the
    middleware runs it on a worker thread."""
    token = token_from_header(header)
    if token is None:
        return Outcome(None, NO_TOKEN)
    grant = oauth.check_token(token)
    if grant is None:
        return Outcome(None, INVALID)
    if agent not in grant.agents:
        return Outcome(None, f"this token may not call the {oauth.AGENTS.get(agent, agent)}",
                       client=grant.client_id)

    local = inbound.get("service_account")
    if not local:
        return _refuse("A2A_SERVICE_ACCOUNT is not set", grant)
    conn = store.connect()
    user = store.get_user_by_username(conn, local)
    if not user or not user["active"]:
        return _refuse(f"account {local!r} is missing or inactive", grant)
    if user["role"] == "admin":
        return _refuse(f"account {local!r} is an Admin", grant)
    if user["must_change_password"]:
        # Harmless for a token -- it never uses the password -- but an Admin
        # who reset the account meant to hold it, so hold it here too.
        return _refuse(f"account {local!r} is waiting for a password change", grant)
    store.touch_seen(conn, user["id"])
    return Outcome(user, client=grant.client_id)
