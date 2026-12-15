"""Who is asking, for a caller that brings a token instead of a cookie.

The A2A endpoint (backend/agents/rollout/a2a.py) is called by other agents,
not by a browser, so there is no session cookie to read. On SAP BTP such a
caller gets a JWT from XSUAA -- through a Destination, usually -- and sends it
as `Authorization: Bearer <jwt>`. This module checks that token and turns it
into one of this application's own accounts, so a run started over A2A is
owned, scoped and logged exactly like one started from the page.

What is checked, all of it required (see `missing_settings`):

  * the signature, against the keys at A2A_JWKS_URL, and never against a key
    URL the token itself names (an XSUAA token carries a `jku` header; trusting
    it would let anyone sign their own token);
  * expiry, the issuer (A2A_ISSUER, which pins the XSUAA tenant) and the
    audience (A2A_AUDIENCE, this application's xsappname);
  * that the token carries A2A_REQUIRED_SCOPE, matched in full. XSUAA prefixes
    a scope with the xsappname (`spark-spine!t42.fitgap.run`), and a suffix
    match would accept another application's scope of the same short name.

Which account the token becomes -- never by matching names alone:

  * a token that names a person (the claim in A2A_USER_CLAIM, `user_name` by
    default -- present when the Destination uses OAuth2UserTokenExchange)
    becomes an account only if A2A_ALLOWED_USERS lists that person, by their
    identity provider (the `origin` claim) and user name:

        A2A_ALLOWED_USERS=sap.custom:maria.silva@solvay.com=maria, sap.custom:j.doe@solvay.com=jdoe

    A person who is not listed is refused, even when a local account happens
    to have the same name: an IdP user called `root` must not become the local
    Admin `root`;
  * a token that names no person (client credentials) becomes the service
    account named by A2A_SERVICE_ACCOUNT. Unset, such tokens are refused;
  * an Admin account is refused either way. A token is a narrower credential
    than a password, and an Admin's reach -- everyone's runs -- is wider than
    any caller of the Copilot needs.

What the caller is told is deliberately plain. A problem with the token itself
(expired, wrongly scoped) is said, because the caller can fix it; anything to
do with accounts is one sentence for every case, so a valid token cannot be
used to learn which accounts exist. The precise reason goes to the log.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from dataclasses import dataclass

from backend.auth import store
from backend.integrations import inbound

log = logging.getLogger(__name__)

# How long the keys fetched from A2A_JWKS_URL are reused before a refresh.
JWKS_CACHE_SECONDS = 600
# A token naming a key not in the cached set triggers a refresh -- XSUAA may
# have rotated -- but at most this often, so a stream of made-up key ids
# cannot turn this server into a key-fetching amplifier.
JWKS_MISS_REFRESH_SECONDS = 60
ALGORITHMS = ["RS256"]
NOT_ALLOWED = "the token's identity is not allowed to call this agent"

REQUIRED = ("A2A_JWKS_URL", "A2A_ISSUER", "A2A_AUDIENCE", "A2A_REQUIRED_SCOPE")


@dataclass
class Outcome:
    user: dict | None
    # Why the token was refused, for the 401 body. Never echoes the token and
    # never says anything about accounts beyond NOT_ALLOWED.
    reason: str = ""
    # The OAuth client the token was issued to, so limits can be per caller
    # app and not only per account (every client-credentials caller shares
    # the one service account).
    client: str = ""


def missing_settings() -> list[str]:
    return [k for k in REQUIRED if not inbound.env(k)]


def required_scope() -> str:
    return inbound.get("required_scope")


def allowed_users() -> dict[tuple[str, str], str]:
    """A2A_ALLOWED_USERS as {(origin, user name lower-cased): local username}."""
    out: dict[tuple[str, str], str] = {}
    for item in inbound.get("allowed_users").split(","):
        item = item.strip()
        if not item:
            continue
        who, sep, local = item.rpartition("=")
        origin, colon, name = who.partition(":")
        if not (sep and colon and origin.strip() and name.strip() and local.strip()):
            log.error("A2A_ALLOWED_USERS: ignoring %r; expected origin:user_name=local_username", item)
            continue
        out[(origin.strip(), name.strip().lower())] = local.strip()
    return out


# --- keys -----------------------------------------------------------------------

def _fetch_jwks(url: str) -> dict:
    """The key set at `url`. https only: a key URL is a trust anchor, and a
    plain-http one can be swapped by anyone on the path."""
    if not url.lower().startswith("https://"):
        raise ValueError("A2A_JWKS_URL must be an https URL")
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "a2a-bearer"})
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 (https checked above)
        return json.loads(resp.read(1_000_000))


class _Keys:
    def __init__(self) -> None:
        self.url = ""
        self.keys: dict[str, object] = {}
        self.fetched = 0.0
        self.lock = threading.Lock()

    def _refresh(self, url: str) -> None:
        import jwt

        data = _fetch_jwks(url)
        keys = {}
        for k in jwt.PyJWKSet.from_dict(data).keys:
            if k.key_id:
                keys[k.key_id] = k
        self.url, self.keys, self.fetched = url, keys, time.monotonic()

    def get(self, url: str, kid: str):
        with self.lock:
            age = time.monotonic() - self.fetched
            if url != self.url or age > JWKS_CACHE_SECONDS:
                self._refresh(url)
            elif kid not in self.keys and age > JWKS_MISS_REFRESH_SECONDS:
                self._refresh(url)
            key = self.keys.get(kid)
        if key is None:
            raise ValueError("the token was signed with a key this server does not know")
        return key


_keys = _Keys()


def forget_keys() -> None:
    with _keys.lock:
        _keys.url, _keys.keys, _keys.fetched = "", {}, 0.0


# --- the token --------------------------------------------------------------------

def token_from_header(value: str | None) -> str | None:
    if not value:
        return None
    kind, _, token = value.strip().partition(" ")
    if kind.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _scopes(claims: dict) -> set[str]:
    raw = claims.get("scope", claims.get("scp", []))
    if isinstance(raw, str):
        raw = raw.split()
    return {str(s) for s in raw or []}


def audience_ok(aud, xsappname: str) -> bool:
    """Whether a token's `aud` names this application. XSUAA does not put the
    bare xsappname there: it lists the client (`sb-<xsappname>`) and, for each
    scope the token carries, the scope minus its last part
    (`spark-spine!t42.fitgap` for `spark-spine!t42.fitgap.run`). So an entry
    counts when it is the xsappname, `sb-` + the xsappname, or starts with the
    xsappname and a dot -- a whole-name match, so `spark-spine!t42` never
    accepts `spark-spine!t420`."""
    want = (xsappname or "").strip()
    if not want:
        return False
    entries = [aud] if isinstance(aud, str) else list(aud or [])
    return any(str(a) in (want, f"sb-{want}") or str(a).startswith(f"{want}.") for a in entries)


def verify(token: str) -> dict:
    """The token's claims, if it passes every check. Raises ValueError with a
    sentence fit for the caller otherwise."""
    import jwt

    missing = missing_settings()
    if missing:
        # Refused rather than half-checked: without an issuer or audience a
        # token from anywhere in the tenant, for any application, would do.
        log.error("A2A bearer tokens refused: %s not set", ", ".join(missing))
        raise ValueError("this server is not configured to accept bearer tokens")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError:
        raise ValueError("the token is not a JWT") from None
    if header.get("alg") not in ALGORITHMS:
        raise ValueError("the token is not signed with RS256")
    try:
        key = _keys.get(inbound.get("jwks_url"), str(header.get("kid") or ""))
    except ValueError:
        raise
    except Exception as exc:
        log.error("A2A: could not fetch the signing keys: %s: %s", type(exc).__name__, exc)
        raise ValueError("the signing keys are unavailable; try again shortly") from None
    try:
        claims = jwt.decode(
            token, key, algorithms=ALGORITHMS,
            issuer=inbound.get("issuer"),
            # The audience is checked below, the way XSUAA writes it.
            options={"require": ["exp", "iss", "aud"], "verify_aud": False},
            leeway=30,
        )
    except jwt.ExpiredSignatureError:
        raise ValueError("the token has expired") from None
    except jwt.InvalidIssuerError:
        raise ValueError("the token was not issued by the expected identity service") from None
    except jwt.InvalidTokenError as exc:
        raise ValueError(f"the token is not valid ({type(exc).__name__})") from None
    if not audience_ok(claims.get("aud"), inbound.get("audience")):
        raise ValueError("the token was not issued for this application")
    scope = required_scope()
    if scope not in _scopes(claims):
        raise ValueError(f"the token does not carry the scope {scope}")
    return claims


def _refuse(why: str, claims: dict) -> Outcome:
    log.warning("A2A token refused: %s (client %s, origin %s, user %s)", why,
                claims.get("client_id") or claims.get("azp"), claims.get("origin"),
                claims.get("user_name"))
    return Outcome(None, NOT_ALLOWED)


def resolve(header: str | None) -> Outcome:
    """The account for an Authorization header. Blocking (it may fetch keys
    and query Postgres), so the middleware runs it on a worker thread."""
    token = token_from_header(header)
    if token is None:
        return Outcome(None, "send an XSUAA token as 'Authorization: Bearer <jwt>'")
    try:
        claims = verify(token)
    except ValueError as exc:
        return Outcome(None, str(exc))

    client = str(claims.get("client_id") or claims.get("azp") or claims.get("cid") or "")
    claim = inbound.get("user_claim") or "user_name"
    person = str(claims.get(claim) or "").strip()
    if person:
        origin = str(claims.get("origin") or "").strip()
        local = allowed_users().get((origin, person.lower()))
        if not local:
            return _refuse(f"{origin}:{person} is not in A2A_ALLOWED_USERS", claims)
    else:
        local = inbound.get("service_account")
        if not local:
            return _refuse("client-credentials token, and A2A_SERVICE_ACCOUNT is not set", claims)

    conn = store.connect()
    user = store.get_user_by_username(conn, local)
    if not user or not user["active"]:
        return _refuse(f"account {local!r} is missing or inactive", claims)
    if user["role"] == "admin":
        return _refuse(f"account {local!r} is an Admin", claims)
    if user["must_change_password"]:
        # Harmless for a token -- it never uses the password -- but an Admin
        # who reset the account meant to hold it, so hold it here too.
        return _refuse(f"account {local!r} is waiting for a password change", claims)
    store.touch_seen(conn, user["id"])
    return Outcome(user, client=client)
