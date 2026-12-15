"""A2A connections on Admin › Integrations (backend/api/admin.py,
backend/integrations/a2a_agents.py, backend/integrations/settings.py).

Run: python backend/tests/test_integration_settings.py

Needs Postgres: everything runs in a throwaway database, created here and
dropped at the end. The promises:

  * only an Admin can list, add, change, test or delete connections;
  * the list shows the inbound endpoint read-only, and every connection;
  * a new connection gets an id from its name, and a duplicate is refused;
  * for the .env-configured knowledge agent, a saved value overrides the
    environment and a blank one falls back to it, and it cannot be deleted
    from the page while it lives in .env;
  * the secret is stored encrypted, never sent back, and kept unless replaced
    or cleared;
  * without a settings key there is no way to store a secret;
  * bad URLs and out-of-range numbers are refused;
  * a change takes effect at once and is in the activity log.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)

from fastapi.testclient import TestClient  # noqa: E402

from backend.auth import middleware, store  # noqa: E402
from backend.integrations import a2a_agents as a2, settings  # noqa: E402
from backend.rag import rag  # noqa: E402

TEST_DATABASE = "docling_test_integration_settings"
_original_base_url = rag.base_url
LIST = "/api/admin/integrations"
A2A = "/api/admin/integrations/a2a"
ENV_KEYS = [*(env for _, env in a2.FIELDS.values()), a2.SECRET_ENV, "SETTINGS_SECRET_KEY", "AUTH_SECRET", "APP_SECRET"]
_saved_env: dict[str, str | None] = {}


def _url(name: str) -> str:
    p = urlsplit(_original_base_url())
    return urlunsplit((p.scheme, p.netloc, f"/{name}", p.query, p.fragment))


def _admin_conn():
    import psycopg

    return psycopg.connect(_url("postgres"), autocommit=True)


def setup() -> None:
    with _admin_conn() as c:
        c.execute(f'DROP DATABASE IF EXISTS "{TEST_DATABASE}" WITH (FORCE)')
        c.execute(f'CREATE DATABASE "{TEST_DATABASE}"')
    rag.base_url = lambda: _url(TEST_DATABASE)
    rag.close()
    rag._schema_ready = False
    middleware.forget()
    for k in ENV_KEYS:
        _saved_env[k] = os.environ.pop(k, None)
    os.environ["SETTINGS_SECRET_KEY"] = "test-settings-key"
    conn = store.connect()
    store.create_user(conn, "root", "root-password", "admin")
    store.create_user(conn, "alice", "alice-password", "user")
    a2.forget()


def teardown() -> None:
    for k, v in _saved_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    settings.forget()
    rag.close()
    rag.base_url = _original_base_url
    with _admin_conn() as c:
        c.execute(f'DROP DATABASE IF EXISTS "{TEST_DATABASE}" WITH (FORCE)')


def _clear_inbound_env() -> None:
    """Importing the app loads .env, which may switch the inbound endpoint on;
    these tests expect it off unless they say otherwise."""
    from backend.integrations import inbound

    for env, _ in inbound.FIELDS.values():
        if env not in _saved_env:
            _saved_env[env] = os.environ.get(env)
        os.environ.pop(env, None)


def client(who: str) -> TestClient:
    from backend.api.app import app

    _clear_inbound_env()

    c = TestClient(app, follow_redirects=False)
    r = c.post("/api/auth/login", json={"username": who, "password": f"{who}-password"})
    assert r.status_code == 200, r.text
    return c


NEW = {"name": "Pricing Agent", "description": "list prices", "enabled": True,
       "card_url": "https://pricing.example.com/.well-known/agent-card.json",
       "token_url": "https://sub.authentication.eu10.hana.ondemand.com/oauth/token",
       "client_id": "sb-caller!t1", "client_secret": "top-secret-value", "max_calls": 4}


def conns(c: TestClient) -> dict:
    return {x["id"]: x for x in c.get(LIST).json()["connections"]}


# --- tests ------------------------------------------------------------------------


def test_only_admins() -> None:
    alice = client("alice")
    assert alice.get(LIST).status_code == 403
    assert alice.post(A2A, json=NEW).status_code == 403
    assert alice.put(A2A + "/x", json=NEW).status_code == 403
    assert alice.delete(A2A + "/x").status_code == 403
    assert alice.post(A2A + "/x/test", json={}).status_code == 403


def test_empty_list_writes_nothing() -> None:
    root = client("root")
    out = root.get(LIST).json()
    assert out["connections"] == [] and out["can_store_secret"]
    assert out["inbound"]["switched_on"] is False and out["inbound"]["mounted"] is False
    assert store.connect().execute("SELECT to_regclass(%s)", (settings.TABLE,)).fetchone()[0] is None


def test_create_and_take_effect() -> None:
    root = client("root")
    r = root.post(A2A, json=NEW)
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["id"] == "pricing_agent" and c["tool"] == "a2a_pricing_agent" and c["enabled"]
    assert c["secret"] == {"set": True, "source": "admin", "unreadable": False}
    assert "top-secret-value" not in r.text and "top-secret-value" not in root.get(LIST).text
    raw = store.connect().execute(f"SELECT secret FROM {settings.TABLE}").fetchone()[0]
    assert raw and "top-secret-value" not in raw
    assert list(conns(root)) == ["pricing_agent"]
    assert [d["name"] for d in a2.definitions(object())] == ["a2a_pricing_agent"]
    assert root.post(A2A, json=NEW).status_code == 409
    assert root.post(A2A, json={**NEW, "name": ""}).status_code == 400
    assert root.post(A2A, json={**NEW, "id": "Bad Id"}).status_code == 400


def test_secret_kept_replaced_cleared() -> None:
    root = client("root")
    keep = {k: v for k, v in NEW.items() if k != "client_secret"}
    root.put(A2A + "/pricing_agent", json=keep)
    assert a2.get("pricing_agent").client_secret() == "top-secret-value"
    root.put(A2A + "/pricing_agent", json={**keep, "client_secret": "second-secret"})
    assert a2.get("pricing_agent").client_secret() == "second-secret"
    c = root.put(A2A + "/pricing_agent", json={**keep, "clear_secret": True}).json()
    assert not c["secret"]["set"] and not c["enabled"]
    assert "client secret is not set" in c["problems"]
    assert root.put(A2A + "/nobody", json=keep).status_code == 404


def test_env_connection_listed_and_overridable() -> None:
    root = client("root")
    os.environ.update({"KNOWLEDGE_AGENT_CARD_URL": "https://ka.example.com/.well-known/agent-card.json",
                       "KNOWLEDGE_AGENT_CLIENT_ID": "from-env"})
    a2.forget()
    try:
        k = conns(root)["knowledge_agent"]
        assert k["env_only"] and k["fields"]["client_id"] == {"value": "from-env", "source": "env",
                                                              "env": "KNOWLEDGE_AGENT_CLIENT_ID"}
        assert root.delete(A2A + "/knowledge_agent").status_code == 400
        k = root.put(A2A + "/knowledge_agent", json={"name": "Knowledge", "client_id": "",
                                                     "max_calls": 5}).json()
        assert k["fields"]["client_id"]["source"] == "env" and k["fields"]["max_calls"]["value"] == 5
        assert k["fields"]["timeout"]["source"] == "default" and not k["env_only"]
        out = root.delete(A2A + "/knowledge_agent").json()
        assert out["still_in_env"] and conns(root)["knowledge_agent"]["env_only"]
    finally:
        os.environ.pop("KNOWLEDGE_AGENT_CARD_URL")
        os.environ.pop("KNOWLEDGE_AGENT_CLIENT_ID")
        a2.forget()


def test_validation() -> None:
    root = client("root")
    url = A2A + "/pricing_agent"
    assert root.put(url, json={**NEW, "card_url": "http://p.example.com/card"}).status_code == 400
    assert root.put(url, json={**NEW, "max_calls": 0}).status_code == 400
    assert root.put(url, json={**NEW, "timeout": 10_000}).status_code == 400


def test_no_key_no_secret() -> None:
    root = client("root")
    # Importing the app loads .env, which may set AUTH_SECRET: clear every source.
    held = {k: os.environ.pop(k, None) for k in ("SETTINGS_SECRET_KEY", "AUTH_SECRET", "APP_SECRET")}
    try:
        r = root.put(A2A + "/pricing_agent", json={**NEW, "client_secret": "another"})
        assert r.status_code == 400 and "SETTINGS_SECRET_KEY" in r.json()["detail"], r.text
        assert root.get(LIST).json()["can_store_secret"] is False
    finally:
        for k, v in held.items():
            if v is not None:
                os.environ[k] = v


def test_changed_key_means_unreadable_not_crash() -> None:
    root = client("root")
    root.put(A2A + "/pricing_agent", json=NEW)
    os.environ["SETTINGS_SECRET_KEY"] = "a-different-key"
    settings.forget()
    try:
        c = conns(root)["pricing_agent"]
        assert c["secret"]["unreadable"] and not c["enabled"]
    finally:
        os.environ["SETTINGS_SECRET_KEY"] = "test-settings-key"
        settings.forget()


def test_test_and_delete_are_logged() -> None:
    root = client("root")
    root.put(A2A + "/pricing_agent", json={**NEW, "client_secret": None, "clear_secret": True})
    out = root.post(A2A + "/pricing_agent/test", json={}).json()
    assert not out["ok"] and out["steps"][0]["step"] == "settings"
    assert root.delete(A2A + "/pricing_agent").json()["deleted"] == "pricing_agent"
    assert conns(root) == {} and root.delete(A2A + "/pricing_agent").status_code == 404
    actions = {r[0] for r in store.connect().execute(
        "SELECT action FROM activity_events WHERE action LIKE 'a2a_connection_%'").fetchall()}
    assert {"a2a_connection_created", "a2a_connection_updated", "a2a_connection_tested",
            "a2a_connection_deleted"} <= actions, actions


INBOUND = "/api/admin/integrations/inbound"
CARD = "/a2a/fitgap/.well-known/agent-card.json"
FIRST_CARD = "/.well-known/agent-card.json"
EVIDENCE_CARD = "/a2a/evidence/.well-known/agent-card.json"
GOOD = {"enabled": True, "evidence_enabled": True, "public_url": "https://spark.example.com/",
        "service_account": "alice"}
KEYS = INBOUND + "/keys"


def test_inbound_saved_on_the_page_goes_live_without_restart() -> None:
    root = client("root")
    assert client("alice").put(INBOUND, json=GOOD).status_code == 403
    assert root.get(CARD).status_code == 404                     # off: the Gate hides it
    r = root.put(INBOUND, json=GOOD)
    assert r.status_code == 200, r.text
    state = r.json()
    assert state["switched_on"] and state["mounted"] and state["problems"] == []
    assert state["fields"]["public_url"] == {"value": "https://spark.example.com", "source": "admin",
                                             "env": "A2A_PUBLIC_URL"}
    assert state["agents"]["evidence"]["mounted"] and state["token_url"] == "https://spark.example.com/a2a/token"
    assert root.get(EVIDENCE_CARD).status_code == 200
    card = root.get(CARD)
    assert card.status_code == 200, card.text
    assert "https://spark.example.com/a2a/fitgap" in card.text
    assert state["agents"]["fitgap"]["card_url"] == "https://spark.example.com" + CARD
    assert '"https://spark.example.com/a2a"' in root.get(FIRST_CARD).text
    # A changed URL is what the next caller reads.
    assert root.put(INBOUND, json={**GOOD, "public_url": "https://other.example.com"}).status_code == 200
    assert "https://other.example.com/a2a/fitgap" in root.get(CARD).text
    # One agent switched off: its card is gone, the other's stays.
    half = root.put(INBOUND, json={**GOOD, "evidence_enabled": False}).json()
    assert half["agents"]["fitgap"]["mounted"] and not half["agents"]["evidence"]["mounted"]
    assert root.get(EVIDENCE_CARD).status_code == 404 and root.get(CARD).status_code == 200
    # Both switched off on the page: gone again, though the routes stay mounted.
    off = root.put(INBOUND, json={**GOOD, "enabled": False, "evidence_enabled": False}).json()
    assert not off["switched_on"] and not off["mounted"]
    assert root.get(CARD).status_code == 404 and root.get(FIRST_CARD).status_code == 404
    assert root.post("/a2a", json={}).status_code in (401, 404)
    events = store.connect().execute(
        "SELECT count(*) FROM activity_events WHERE action = 'a2a_inbound_updated'").fetchone()[0]
    assert events == 4
    # The saved row is not an outbound connection, and its name can't be taken.
    assert root.get(LIST).json()["connections"] == []
    assert root.post(A2A, json={**NEW, "id": "a2a_inbound"}).status_code == 409
    root.put(INBOUND, json={"enabled": False})


def test_inbound_blank_falls_back_to_env() -> None:
    root = client("root")
    os.environ["A2A_PUBLIC_URL"] = "https://env.example.com"
    try:
        f = root.put(INBOUND, json={"enabled": False}).json()["fields"]
        assert f["public_url"] == {"value": "https://env.example.com", "source": "env",
                                   "env": "A2A_PUBLIC_URL"}
        f = root.put(INBOUND, json={"enabled": False,
                                    "public_url": "https://page.example.com"}).json()["fields"]
        assert f["public_url"]["value"] == "https://page.example.com" and f["public_url"]["source"] == "admin"
    finally:
        os.environ.pop("A2A_PUBLIC_URL", None)
        root.put(INBOUND, json={"enabled": False})


def test_inbound_validation() -> None:
    root = client("root")
    bad = [{"public_url": "http://spark.example.com"},
           {"public_url": "https://spark.example.com/app"},
           {"service_account": "nobody"},
           {"service_account": "root"}]
    for extra in bad:
        r = root.put(INBOUND, json={**GOOD, **extra})
        assert r.status_code == 400, (extra, r.text)
    assert root.put(INBOUND, json={**GOOD, "public_url": "http://localhost:8000"}).status_code == 200
    root.put(INBOUND, json={"enabled": False})


def test_connection_keys() -> None:
    root, alice = client("root"), client("alice")
    assert alice.post(KEYS, json={"name": "BTP app", "agents": ["fitgap"]}).status_code == 403
    for bad in ({"name": "", "agents": ["fitgap"]}, {"name": "BTP app", "agents": []},
                {"name": "BTP app", "agents": ["everything"]}):
        assert root.post(KEYS, json=bad).status_code == 400, bad
    made = root.post(KEYS, json={"name": "BTP app", "agents": ["evidence", "fitgap"]}).json()
    key, secret = made["key"], made["client_secret"]
    assert key["client_id"].startswith("spark-") and len(secret) > 30
    # The secret is shown once and never listed.
    listed = root.get(LIST).json()["inbound"]["keys"]
    assert [k["client_id"] for k in listed] == [key["client_id"]]
    assert secret not in json.dumps(root.get(LIST).json())
    cid = key["client_id"]
    out = root.patch(f"{KEYS}/{cid}", json={"agents": ["evidence"], "name": "BTP app (dev)"}).json()
    assert out["key"]["agents"] == ["evidence"] and out["key"]["name"] == "BTP app (dev)"
    assert root.patch(f"{KEYS}/{cid}", json={"active": False}).json()["key"]["active"] is False
    renewed = root.post(f"{KEYS}/{cid}/secret").json()
    assert renewed["client_secret"] != secret
    assert alice.delete(f"{KEYS}/{cid}").status_code == 403
    assert root.delete(f"{KEYS}/{cid}").status_code == 200
    assert root.delete(f"{KEYS}/{cid}").status_code == 404
    assert root.get(LIST).json()["inbound"]["keys"] == []
    actions = {r[0] for r in store.connect().execute(
        "SELECT action FROM activity_events WHERE action LIKE 'a2a_key_%'").fetchall()}
    assert actions == {"a2a_key_created", "a2a_key_updated", "a2a_key_secret_renewed",
                       "a2a_key_deleted"}, actions


TESTS = [test_only_admins, test_empty_list_writes_nothing, test_create_and_take_effect,
         test_secret_kept_replaced_cleared, test_env_connection_listed_and_overridable,
         test_validation, test_no_key_no_secret, test_changed_key_means_unreadable_not_crash,
         test_test_and_delete_are_logged,
         # last: they create the settings table the first tests expect absent
         test_inbound_saved_on_the_page_goes_live_without_restart, test_inbound_blank_falls_back_to_env,
         test_inbound_validation, test_connection_keys]


def main() -> int:
    setup()
    failed = 0
    try:
        for t in TESTS:
            try:
                t()
                print(f"ok    {t.__name__}")
            except Exception as exc:
                failed += 1
                print(f"FAIL  {t.__name__}: {type(exc).__name__}: {exc}")
    finally:
        teardown()
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
