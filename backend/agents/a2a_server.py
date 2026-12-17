"""Every A2A endpoint this application serves, and the token endpoint in
front of them.

  GET  /a2a/fitgap/.well-known/agent-card.json     the Fit-Gap Copilot's card
  POST /a2a/fitgap                                 the Fit-Gap Copilot
  GET  /.well-known/agent-card.json                its first card, pointing at /a2a
  POST /a2a                                        its first endpoint, kept for old callers
  GET  /a2a/evidence/.well-known/agent-card.json   the Evidence Agent's card
  POST /a2a/evidence                               the Evidence Agent
  POST /a2a/token                                  a token for a connection key
  GET  /.well-known/ai-catalog.json                the list of the agents above

Each agent has its own switch (backend/integrations/inbound.py) and shares the
rest: the public URL, the account calls run as, and the connection keys
(backend/auth/oauth.py). An agent's routes are added to the app the first time
a request needs them after it is switched on and complete, so a change on
Admin › Integrations takes effect without a restart; until then the Gate
answers 404 for them. The token endpoint is there whenever any agent is live.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import threading
from urllib.parse import unquote_plus, urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse

from backend.auth.middleware import A2A_TOKEN_PATH, a2a_agent

log = logging.getLogger(__name__)

_lock = threading.Lock()


def agents() -> dict:
    """oauth.AGENTS key -> the module serving that agent. Each has
    CARD_PATH, live(), mount(app), problems() and MOUNTED."""
    from backend.agents.evidence import a2a as evidence
    from backend.agents.rollout import a2a as fitgap

    return {"fitgap": fitgap, "evidence": evidence}


def live_agents() -> set[str]:
    return {name for name, mod in agents().items() if mod.live()}


def ensure(agent: str, app) -> bool:
    """Mount `agent`'s routes if it is live and they are not there yet.
    True when they are there and the agent is live."""
    mod = agents()[agent]
    if not mod.live():
        return False
    if mod.MOUNTED:
        return True
    with _lock:
        return mod.MOUNTED or mod.mount(app)


def _agent_for(path: str) -> str | None:
    from backend.agents.rollout import a2a as fitgap

    if path == fitgap.LEGACY_CARD_PATH:
        return "fitgap"
    if path == A2A_TOKEN_PATH:
        return None
    return a2a_agent(path)


class Gate:
    """ASGI middleware in front of the cards and the endpoints: 404 while an
    agent is off or incomplete, and its routes mounted on the first request
    after an Admin completes the settings -- in every worker process, since
    each one reads the same saved settings."""

    def __init__(self, inner, fastapi_app):
        self.inner = inner
        self.fastapi_app = fastapi_app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            agent = _agent_for(scope.get("path", ""))
            if agent is not None and not await asyncio.to_thread(ensure, agent, self.fastapi_app):
                await send({"type": "http.response.start", "status": 404,
                            "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": b'{"detail":"Not Found"}'})
                return
        await self.inner(scope, receive, send)


# --- the token endpoint -----------------------------------------------------------

def _no_store(body: dict, status: int = 200, extra: dict | None = None) -> JSONResponse:
    # RFC 6749 section 5.1: token responses must not be cached.
    return JSONResponse(body, status_code=status,
                        headers={"Cache-Control": "no-store", "Pragma": "no-cache", **(extra or {})})


def _basic(header: str | None) -> tuple[str, str] | None:
    if not header or not header.lower().startswith("basic "):
        return None
    try:
        raw = base64.b64decode(header[6:].strip(), validate=True).decode()
    except (ValueError, UnicodeDecodeError):
        return None
    cid, sep, secret = raw.partition(":")
    if not sep:
        return None
    # RFC 6749 section 2.3.1: both halves are form-encoded before base64.
    return unquote_plus(cid), unquote_plus(secret)


async def token(request: Request) -> JSONResponse:
    """OAuth 2.0 client credentials (RFC 6749 section 4.4). The key's ID and
    secret come in a Basic header (what a BTP Destination sends) or in the
    form body; `scope` may name some of the key's agents."""
    from backend.auth import oauth

    live = await asyncio.to_thread(live_agents)
    if not live:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    try:
        form = await request.form()
    except Exception:
        return _no_store({"error": "invalid_request",
                          "error_description": "Send an application/x-www-form-urlencoded body."}, 400)
    if form.get("grant_type") != "client_credentials":
        return _no_store({"error": "unsupported_grant_type",
                          "error_description": "Only grant_type=client_credentials is supported."}, 400)
    basic = _basic(request.headers.get("authorization"))
    cid, secret = basic or (str(form.get("client_id") or ""), str(form.get("client_secret") or ""))
    try:
        body = await asyncio.to_thread(oauth.issue_token, cid, secret,
                                       str(form.get("scope") or ""), live)
    except oauth.OAuthError as exc:
        extra = {"WWW-Authenticate": 'Basic realm="a2a"'} if exc.status == 401 else None
        return _no_store({"error": exc.error, "error_description": exc.description}, exc.status, extra)
    return _no_store(body)


# --- the catalogue ----------------------------------------------------------------

CATALOG_PATH = "/.well-known/ai-catalog.json"


def build_catalog() -> dict | None:
    """The live agents in the AI Catalog format (ai-catalog.io, version 0.9, a
    draft), so that a system knowing only our domain can find them. Public,
    like the cards it points at; None while no agent is live."""
    from backend.integrations import inbound

    base = inbound.get("public_url").rstrip("/")
    host = urlsplit(base).hostname or ""
    live = live_agents()
    entries, owner = [], ""
    for name, mod in agents().items():
        if name not in live:
            continue
        card = mod.build_card()
        owner = card.provider.organization
        entries.append({
            "identifier": f"urn:air:{host}:{name}",
            "displayName": card.name,
            "type": "application/a2a-agent-card+json",
            "url": f"{base}{mod.CARD_PATH}",
            "description": card.description,
            "version": card.version,
            "tags": [t for s in card.skills for t in s.tags],
            "representativeQueries": [q for s in card.skills for q in s.examples][:5],
        })
    if not entries:
        return None
    return {"specVersion": "0.9", "host": {"displayName": owner, "identifier": host}, "entries": entries}


async def catalog() -> JSONResponse:
    body = await asyncio.to_thread(build_catalog)
    if body is None:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return JSONResponse(body, media_type="application/ai-catalog+json",
                        headers={"Cache-Control": "public, max-age=60"})


def install(app) -> None:
    """Called once by app.py: the gate, the token and catalogue routes, and the routes of
    every agent already live."""
    app.add_middleware(Gate, fastapi_app=app)
    app.add_api_route(A2A_TOKEN_PATH, token, methods=["POST"], include_in_schema=False)
    app.add_api_route(CATALOG_PATH, catalog, methods=["GET"], include_in_schema=False)
    for name, mod in agents().items():
        if mod.enabled():
            ensure(name, app)
            if not mod.MOUNTED:
                log.error("A2A is switched on for %s but its endpoint is NOT mounted: %s. "
                          "See docs/a2a.md or Admin › Integrations.", name, "; ".join(mod.problems()))


__all__ = ["install", "ensure", "live_agents", "agents", "Gate", "token"]
