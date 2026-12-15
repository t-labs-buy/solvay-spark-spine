"""Settings of the application's own A2A endpoints -- the Fit-Gap Copilot
(backend/agents/rollout/a2a.py) and the Evidence Agent
(backend/agents/evidence/a2a.py) -- editable on Admin › Integrations.

Each setting is read here, never straight from os.environ: a value an Admin
saved wins, and the A2A_* line in .env is the fallback, so a deployment
configured in .env keeps working and the Admin page can take over one value
at a time. Clearing a field on the page falls back to .env again.

Nothing here is secret. Callers sign in with connection keys
(backend/auth/oauth.py), which live in tables of their own, with only a hash
of each secret kept.

Saved values live in integration_settings under the name NAME
(backend/integrations/settings.py), cached for a few seconds, so a change
takes effect on the next request without a restart.
"""
from __future__ import annotations

import os

from backend.integrations import settings

NAME = "a2a_inbound"

# key -> (.env variable, default)
FIELDS: dict[str, tuple[str, str]] = {
    "enabled": ("A2A_ENABLED", ""),
    "evidence_enabled": ("A2A_EVIDENCE_ENABLED", ""),
    "public_url": ("A2A_PUBLIC_URL", ""),
    "service_account": ("A2A_SERVICE_ACCOUNT", ""),
}
# The switch of each agent, by its oauth.AGENTS key.
SWITCHES = {"fitgap": "enabled", "evidence": "evidence_enabled"}
ENV = {env: key for key, (env, _) in FIELDS.items()}

_TRUE = ("1", "true", "yes", "on")


def _stored() -> dict:
    return settings.load(NAME)[0]


def _set(value) -> bool:
    # A switch saved as False is a real choice, so it counts as set; text
    # counts only when it is not blank.
    return isinstance(value, bool) or str(value).strip() != ""


def source(key: str) -> str:
    """'admin', 'env' or 'default'."""
    stored = _stored()
    if key in stored and _set(stored[key]):
        return "admin"
    return "env" if os.environ.get(FIELDS[key][0], "").strip() else "default"


def get(key: str) -> str:
    """The value in force, as text (stripped)."""
    stored = _stored()
    if key in stored and _set(stored[key]):
        value = stored[key]
        if isinstance(value, bool):
            return "1" if value else ""
        return str(value).strip()
    return os.environ.get(FIELDS[key][0], "").strip() or FIELDS[key][1]


def env(name: str) -> str:
    """get() by the .env name, for code that still speaks A2A_*."""
    return get(ENV[name])


def switched_on(agent: str) -> bool:
    return get(SWITCHES[agent]).lower() in _TRUE


def enabled() -> bool:
    """The Fit-Gap Copilot's switch."""
    return switched_on("fitgap")


def meta() -> dict:
    return settings.load(NAME)[2]


def problems() -> list[str]:
    """What stops every agent's endpoint from opening, whichever is switched
    on: a public URL a caller can actually reach, and an account for the
    calls to run as. A card that advertised localhost to BTP, or an endpoint
    that refused every token, would send callers somewhere that cannot work."""
    from urllib.parse import urlsplit

    out = []
    url = get("public_url").rstrip("/")
    if not url:
        out.append("A2A_PUBLIC_URL is not set")
    else:
        parts = urlsplit(url)
        local = parts.hostname in ("localhost", "127.0.0.1", "::1")
        if parts.scheme != "https" and not (parts.scheme == "http" and local):
            out.append("A2A_PUBLIC_URL must be https (plain http only for localhost)")
        if parts.path:
            # Callers look for the card at the root of the host; an app served
            # under a path would need the proxy to serve /.well-known there too.
            out.append("A2A_PUBLIC_URL must be the bare origin, without a path")
    if not get("service_account"):
        out.append("A2A_SERVICE_ACCOUNT is not set")
    return out
