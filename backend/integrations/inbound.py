"""Settings of the Copilot's own A2A endpoint (backend/agents/rollout/a2a.py),
editable on Admin › Integrations.

Each setting is read here, never straight from os.environ: a value an Admin
saved wins, and the A2A_* line in .env is the fallback, so a deployment
configured in .env keeps working and the Admin page can take over one value
at a time. Clearing a field on the page falls back to .env again.

Nothing here is secret: the endpoint checks tokens against XSUAA's public
keys, so no client secret is stored for this direction.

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
    "public_url": ("A2A_PUBLIC_URL", ""),
    "jwks_url": ("A2A_JWKS_URL", ""),
    "issuer": ("A2A_ISSUER", ""),
    "audience": ("A2A_AUDIENCE", ""),
    "required_scope": ("A2A_REQUIRED_SCOPE", ""),
    "token_url": ("A2A_TOKEN_URL", ""),
    "service_account": ("A2A_SERVICE_ACCOUNT", ""),
    "allowed_users": ("A2A_ALLOWED_USERS", ""),
    "user_claim": ("A2A_USER_CLAIM", "user_name"),
}
ENV = {env: key for key, (env, _) in FIELDS.items()}

_TRUE = ("1", "true", "yes", "on")


def _stored() -> dict:
    return settings.load(NAME)[0]


def source(key: str) -> str:
    """'admin', 'env' or 'default'."""
    stored = _stored()
    if key in stored and str(stored[key]).strip() != "":
        return "admin"
    return "env" if os.environ.get(FIELDS[key][0], "").strip() else "default"


def get(key: str) -> str:
    """The value in force, as text (stripped)."""
    stored = _stored()
    if key in stored and str(stored[key]).strip() != "":
        value = stored[key]
        if isinstance(value, bool):
            return "1" if value else ""
        return str(value).strip()
    return os.environ.get(FIELDS[key][0], "").strip() or FIELDS[key][1]


def env(name: str) -> str:
    """get() by the .env name, for code that still speaks A2A_*."""
    return get(ENV[name])


def enabled() -> bool:
    return get("enabled").lower() in _TRUE


def meta() -> dict:
    return settings.load(NAME)[2]
