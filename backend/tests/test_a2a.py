"""The A2A agents -- the Fit-Gap Copilot and the Evidence Agent -- and the
token endpoint in front of them.

Run: python backend/tests/test_a2a.py

Needs Postgres, but not the corpus, not Ollama and not an Anthropic key:
accounts and connection keys live in a throwaway database created and dropped
here, and the Copilot's orchestrator, the Evidence Agent's investigation and
the upload pipeline are replaced by stand-ins -- so nothing calls a model and
nothing is converted. What is tested is what the endpoints promise:

  * POST /a2a/token is OAuth 2.0 client credentials: a key's ID and secret
    (Basic header or form body) buy a short-lived token, never cached; a wrong
    secret, an unknown or switched-off key, another grant type or a scope the
    key does not have are refused with the standard error; a new secret or a
    deleted key ends the tokens issued before;
  * each Agent Card is public, says where and how to call, names the token
    URL and its agent's scope, and is readable by 1.0 and 0.3 clients alike;
    an endpoint is not mounted when a setting it needs is missing, and an
    agent switched off answers 404 while the other keeps working;
  * an endpoint takes a valid token for its own agent and nothing else -- not
    a signed-in cookie, not a made-up, expired or revoked token, not a token
    for the other agent; account problems are one sentence for every case;
  * an oversized or length-less body is refused before it is read, and a
    caller sending too many requests is slowed down;
  * a message becomes one Copilot run, owned by the service account, with the
    documents uploaded under the right role and the text part as question;
    the results come back as artifacts and a completed task, and the task's
    history does not keep the documents' bytes;
  * a request the Copilot refuses ends `rejected`; a run that fails ends
    `failed` without the exception's text;
  * one key cannot read another's task; one key cannot start more runs at
    once than the limit allows, and does not use up another key's slots; a
    follow-up on an existing task is refused at once; a cancelled task stops
    its run;
  * a question to the Evidence Agent becomes one investigation, and its
    answer comes back as an artifact; a question it cannot take ends
    `rejected`;
  * 0.3 clients (`message/send`) still work;
  * contact details are masked in a stream even when a chunk boundary cuts
    one in two.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)

from fastapi.testclient import TestClient

from backend.auth import middleware, oauth, store
from backend.rag import rag

TEST_DATABASE = "docling_test_a2a"
_original_base_url = rag.base_url

SETTINGS = {
    "A2A_ENABLED": "1",
    "A2A_EVIDENCE_ENABLED": "1",
    "A2A_PUBLIC_URL": "https://spark.example.com",
    "A2A_SERVICE_ACCOUNT": "a2a-service",
    "A2A_MAX_RUNS_PER_CALLER": "1",
    "A2A_MAX_REQUESTS_PER_MINUTE": "1000",
}
TOKEN_URL = "https://spark.example.com/a2a/token"

# Connection keys made in setup(): name -> (agents, client_id, secret).
KEYS: dict[str, list] = {
    "main": [["fitgap", "evidence"]],
    "other": [["fitgap", "evidence"]],
    "chatty": [["fitgap"]],
    "quiet": [["fitgap"]],
    "fitgap_only": [["fitgap"]],
    "evidence_only": [["evidence"]],
}


def _url(name: str) -> str:
    p = urlsplit(_original_base_url())
    return urlunsplit((p.scheme, p.netloc, f"/{name}", p.query, p.fragment))


def _admin_conn():
    import psycopg

    return psycopg.connect(_url("postgres"), autocommit=True)


# --- stand-ins ------------------------------------------------------------------

class Fake:
    """What the stand-in orchestrator and upload pipeline saw, and how the
    next run should behave."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.requests: list = []
        self.added: list[tuple[str, str, str, bytes]] = []
        self.mode = "ok"
        self.stopped = threading.Event()
        self.release = threading.Event()
        self.questions: list = []


fake = Fake()


def fake_run(req, stop=None):
    fake.requests.append(req)
    run_id = f"ro_{uuid.uuid4().hex[:10]}"
    if fake.mode == "refuse":
        yield "error", {"message": "Out of scope.", "refused": True, "guardrail": {"allowed": False}}
        return
    if fake.mode == "bad_request":
        yield "error", {"message": "'9.9' does not resolve to a BPML process."}
        return
    yield "scope", {"run_id": run_id, "scope_label": "4.0 Order to Cash", "subject": req.subject,
                    "model": "stand-in"}
    yield "stage", {"stage": "asis", "status": "running", "detail": "Reading"}
    if fake.mode == "block":
        # Until the test lets go, or the caller cancels.
        while not (stop and stop.is_set()) and not fake.release.is_set():
            time.sleep(0.02)
        if stop and stop.is_set():
            fake.stopped.set()
            yield "error", {"message": "stopped"}
            return
    if fake.mode == "fail":
        yield "error", {"message": "RuntimeError: connection to 10.0.0.7:5432 went away"}
        return
    yield "asis", {"steps": [{"id": "S1", "name": "Create sales order"}], "country": req.country}
    yield "stage", {"stage": "asis", "status": "done", "detail": "1 atomic steps"}
    yield "gate", {"hard": 0, "soft": 1, "items": []}
    yield "analysis", {"headline": "Mostly aligned", "deviations": [{"gap_id": "G1"}]}
    yield "scores", {"gt_alignment": 82, "counts": {}}
    yield "sources", {"ignored": True}
    yield "done", {"run_id": run_id, "seconds": 1.0, "input_tokens": 10, "output_tokens": 5,
                   "tool_calls": 2}


_sessions: dict[str, int] = {}


def install_fakes() -> None:
    from backend.agents.rollout import orchestrator
    from backend.core import uploads

    orchestrator.run = fake_run

    def new_session(user_id=None):
        sid = uuid.uuid4().hex[:12]
        _sessions[sid] = user_id
        return sid

    def add_file(sid, src, name, role=None, on_event=None):
        fake.added.append((sid, name, role, Path(src).read_bytes()))
        return {"name": name, "role": role}

    uploads.new_session = new_session
    uploads.add_file = add_file
    uploads.sweep = lambda: 0
    uploads.close = lambda: None
    uploads.exists = lambda sid: sid in _sessions
    uploads.owner = lambda sid: _sessions.get(sid)

    from backend.agents.evidence import agent as ev_agent

    ev_agent.run = fake_investigation


def fake_investigation(question, holdout=False, on_event=None, categories=None, memory=False,
                       stop=None):
    fake.questions.append((question, list(categories or []), memory))
    if fake.mode == "fail":
        yield "error", {"message": "RuntimeError: connection to 10.0.0.7:5432 went away"}
        return
    yield "tool_call", {"tool": "search_corpus", "engine": "corpus", "summary": "8 passages",
                        "arguments": {"query": question}}
    yield "answer", {"question": question, "state": "answered",
                     "answer": "Credit checks run at order entry.",
                     "claims": [{"text": "Checked at order entry", "score": 3}],
                     "open_questions": [], "limits": []}
    yield "evaluation", {"score": 0.9}


# --- set-up ---------------------------------------------------------------------

def setup() -> None:
    with _admin_conn() as c:
        c.execute(f'DROP DATABASE IF EXISTS "{TEST_DATABASE}" WITH (FORCE)')
        c.execute(f'CREATE DATABASE "{TEST_DATABASE}"')
    rag.base_url = lambda: _url(TEST_DATABASE)
    rag.close()
    rag._schema_ready = False
    middleware.forget()
    oauth.forget()
    oauth._ready.clear()
    os.environ["ADMIN_USERNAME"] = "root"
    os.environ["ADMIN_PASSWORD"] = "root-password"
    os.environ.update(SETTINGS)
    conn = store.connect()
    store.create_user(conn, "a2a-service", "service-password-1")
    store.create_user(conn, "alice", "alice-password-1")
    store.create_user(conn, "boss", "boss-password-11", "admin")
    bob = store.create_user(conn, "bob", "bob-password-11")
    store.update_user(conn, bob["id"], active=False)
    for name, entry in KEYS.items():
        key, secret = oauth.create_client(name, entry[0], by="test")
        entry[1:] = [key["client_id"], secret]
    install_fakes()


def teardown() -> None:
    rag.close()
    rag.base_url = _original_base_url
    with _admin_conn() as c:
        c.execute(f'DROP DATABASE IF EXISTS "{TEST_DATABASE}" WITH (FORCE)')


_client: TestClient | None = None


def client() -> TestClient:
    global _client
    if _client is None:
        from backend.api.app import app

        _client = TestClient(app, follow_redirects=False)
    return _client


_tokens: dict[tuple[str, str], str] = {}


def get_token(key: str = "main", scope: str = "", *, basic: bool = True):
    """POST /a2a/token for a key made in setup()."""
    _, cid, secret = KEYS[key]
    data = {"grant_type": "client_credentials"}
    if scope:
        data["scope"] = scope
    if basic:
        return client().post("/a2a/token", data=data, auth=(cid, secret))
    return client().post("/a2a/token", data={**data, "client_id": cid, "client_secret": secret})


def token(key: str = "main", scope: str = "") -> str:
    """A working token for a key, fetched once and reused."""
    if (key, scope) not in _tokens:
        r = get_token(key, scope)
        assert r.status_code == 200, r.text
        _tokens[(key, scope)] = r.json()["access_token"]
    return _tokens[(key, scope)]


def rpc(method: str, params: dict, tok: str | None = None, version: str = "1.0",
        path: str = "/a2a/fitgap"):
    headers = {"A2A-Version": version}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    return client().post(path, json={"jsonrpc": "2.0", "id": str(uuid.uuid4()),
                                     "method": method, "params": params}, headers=headers)


PDF = b"%PDF-1.4 stand-in As-Is document"


def message(data: dict | None = None, *, text: str | None = None, files=None) -> dict:
    parts: list[dict] = []
    if data is not None:
        parts.append({"data": data, "mediaType": "application/json"})
    if text:
        parts.append({"text": text})
    for f in files if files is not None else [("brazil-otc-asis.pdf", PDF, None)]:
        name, raw, role = f
        part = {"raw": base64.b64encode(raw).decode(), "filename": name,
                "mediaType": "application/pdf"}
        if role:
            part["metadata"] = {"role": role}
        parts.append(part)
    return {"message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": parts}}


def send(params: dict, tok: str | None = None, path: str = "/a2a/fitgap") -> dict:
    r = rpc("SendMessage", params, tok or token(), path=path)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "error" not in body, body
    return body["result"]["task"]


def state(task: dict) -> str:
    return task["status"]["state"]


def status_text(task: dict) -> str:
    return " ".join(p.get("text", "") for p in task["status"].get("message", {}).get("parts", []))


# --- tests ----------------------------------------------------------------------

def test_card_is_public_and_readable_by_both_versions() -> None:
    r = client().get("/a2a/fitgap/.well-known/agent-card.json")
    assert r.status_code == 200, r.text
    card = r.json()
    assert card["name"] == "Fit-Gap Copilot"
    versions = [(i["url"], i["protocolBinding"], i["protocolVersion"])
                for i in card["supportedInterfaces"]]
    assert versions == [("https://spark.example.com/a2a/fitgap", "JSONRPC", "1.0"),
                        ("https://spark.example.com/a2a/fitgap", "JSONRPC", "0.3")], versions
    # What a 0.3 client reads.
    assert card["url"] == "https://spark.example.com/a2a/fitgap", card.get("url")
    assert card["preferredTransport"] == "JSONRPC" and card["protocolVersion"] == "0.3"
    assert card["skills"][0]["id"] == "fit-to-standard"
    flow = card["securitySchemes"]["oauth2"]["oauth2SecurityScheme"]["flows"]["clientCredentials"]
    assert flow["tokenUrl"] == TOKEN_URL and list(flow["scopes"]) == ["fitgap"], flow
    assert card["capabilities"]["streaming"] is True


def test_the_first_address_still_works() -> None:
    """Callers set up when the Copilot was the only agent read the root card
    and call /a2a. Both stay, with the same tasks as /a2a/fitgap."""
    r = client().get("/.well-known/agent-card.json")
    assert r.status_code == 200, r.text
    card = r.json()
    assert card["name"] == "Fit-Gap Copilot"
    assert card["url"] == "https://spark.example.com/a2a", card.get("url")
    assert {i["url"] for i in card["supportedInterfaces"]} == {"https://spark.example.com/a2a"}
    # The token check is the same at both endpoints.
    assert rpc("GetTask", {"id": "x"}, path="/a2a").status_code == 401
    assert rpc("GetTask", {"id": "x"}, path="/a2a/fitgap").status_code == 401
    assert rpc("GetTask", {"id": "x"}, token("evidence_only"), path="/a2a").status_code == 401
    # One task store behind both: a task started at one is read at the other.
    task = send(message({"country": "Brazil", "scope_bpml": "4.0"}, text="Where does Brazil deviate?"),
                path="/a2a")
    r = rpc("GetTask", {"id": task["id"]}, token(), path="/a2a/fitgap")
    assert r.status_code == 200 and r.json()["result"]["id"] == task["id"], r.text


def test_token_endpoint() -> None:
    c = client()
    # A BTP Destination sends the key in a Basic header; a form body works too.
    for basic in (True, False):
        r = get_token("main", basic=basic)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["token_type"] == "Bearer" and body["expires_in"] > 0
        assert body["scope"] == "evidence fitgap", body
        assert r.headers["cache-control"] == "no-store"
    _, cid, secret = KEYS["main"]
    refused = {
        "wrong secret": ((cid, "not-the-secret"), {}, 401, "invalid_client"),
        "unknown key": (("spark-000000000000", secret), {}, 401, "invalid_client"),
        "no key": (None, {}, 401, "invalid_client"),
        "another grant": ((cid, secret), {"grant_type": "password"}, 400, "unsupported_grant_type"),
        "a scope it lacks": (tuple(KEYS["fitgap_only"][1:]), {"scope": "evidence"}, 400, "invalid_scope"),
        "a made-up scope": ((cid, secret), {"scope": "admin"}, 400, "invalid_scope"),
    }
    for name, (auth, extra, status, error) in refused.items():
        data = {"grant_type": "client_credentials", **extra}
        r = c.post("/a2a/token", data=data, auth=auth) if auth else c.post("/a2a/token", data=data)
        assert r.status_code == status and r.json()["error"] == error, f"{name}: {r.text}"
    assert "basic" in c.post("/a2a/token", data={"grant_type": "client_credentials"},
                             auth=(cid, "wrong")).headers["www-authenticate"].lower()
    # Asking for less than the key may do gives a token for just that.
    narrow = get_token("main", "evidence").json()
    assert narrow["scope"] == "evidence"
    r = rpc("GetTask", {"id": "x"}, narrow["access_token"])
    assert r.status_code == 401 and "may not call the Fit-Gap Copilot" in r.text, r.text
    assert rpc("GetTask", {"id": "x"}, narrow["access_token"], path="/a2a/evidence").status_code == 200


def test_switching_a_key_off_renewing_or_deleting_it_ends_its_tokens() -> None:
    key, secret = oauth.create_client("short-lived", ["fitgap"])
    cid = key["client_id"]

    def fresh():
        r = client().post("/a2a/token", data={"grant_type": "client_credentials"}, auth=(cid, secret))
        assert r.status_code == 200, r.text
        return r.json()["access_token"]

    tok = fresh()
    assert rpc("GetTask", {"id": "x"}, tok).status_code == 200
    oauth.update_client(cid, active=False)
    assert rpc("GetTask", {"id": "x"}, tok).status_code == 401
    assert client().post("/a2a/token", data={"grant_type": "client_credentials"},
                         auth=(cid, secret)).status_code == 401
    oauth.update_client(cid, active=True)
    tok = fresh()
    _, secret = oauth.new_secret(cid)
    assert rpc("GetTask", {"id": "x"}, tok).status_code == 401
    tok = fresh()
    oauth.delete_client(cid)
    assert rpc("GetTask", {"id": "x"}, tok).status_code == 401


def test_not_mounted_when_misconfigured() -> None:
    from backend.agents.rollout import a2a

    saved = dict(os.environ)
    try:
        assert a2a.problems() == []
        for name in ("A2A_PUBLIC_URL", "A2A_SERVICE_ACCOUNT"):
            os.environ.pop(name)
            assert any(name in p for p in a2a.problems()), name
            os.environ[name] = saved[name]
        for url, ok in (("http://spark.example.com", False),
                        ("https://spark.example.com/demo/fit-gap-copilot", False),
                        ("http://localhost:8000", True),
                        ("https://spark.example.com/", True)):
            os.environ["A2A_PUBLIC_URL"] = url
            assert (a2a.problems() == []) is ok, (url, a2a.problems())
        os.environ.pop("A2A_SERVICE_ACCOUNT")
        from fastapi import FastAPI

        bare = FastAPI()
        assert a2a.mount(bare) is False
        assert not [r for r in bare.routes if getattr(r, "path", "") in
                    ("/a2a", "/a2a/fitgap", "/.well-known/agent-card.json",
                     "/a2a/fitgap/.well-known/agent-card.json")]
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_no_token_no_entry() -> None:
    r = rpc("SendMessage", message({}))
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer"), r.text
    # Signed in through the page is not enough: the cookie is ignored here.
    c = client()
    assert c.post("/api/auth/login", json={"username": "alice",
                                           "password": "alice-password-1"}).status_code == 200
    r = rpc("SendMessage", message({}))
    c.post("/api/auth/logout")
    assert r.status_code == 401, r.text


def test_bad_tokens_are_refused() -> None:
    fake.reset()
    expired = token("other")
    store.connect().execute("UPDATE a2a_tokens SET expires_at = now() - interval '1 second'")
    oauth.forget()
    _tokens.clear()
    cases = {
        "made up": "x" * 43,
        "garbage": "not a token",
        "expired": expired,
        "for the other agent": token("evidence_only"),
    }
    for name, tok in cases.items():
        r = rpc("SendMessage", message({}), tok)
        assert r.status_code == 401, f"{name}: {r.status_code} {r.text}"
    assert rpc("SendMessage", message({}), token("fitgap_only"),
               path="/a2a/evidence").status_code == 401
    assert fake.requests == []


def test_account_problems_are_one_sentence() -> None:
    fake.reset()
    saved = os.environ["A2A_SERVICE_ACCOUNT"]
    bodies = set()
    try:
        # An Admin, an inactive account, and one that does not exist.
        for account in ("boss", "bob", "nobody"):
            os.environ["A2A_SERVICE_ACCOUNT"] = account
            r = rpc("SendMessage", message({}), token())
            assert r.status_code == 401, f"{account}: {r.status_code} {r.text}"
            bodies.add(r.text)
    finally:
        os.environ["A2A_SERVICE_ACCOUNT"] = saved
    # A valid token learns nothing about which accounts exist.
    assert len(bodies) == 1, bodies
    assert fake.requests == []


def test_body_limits() -> None:
    saved = os.environ.get("A2A_MAX_UPLOAD_MB")
    os.environ["A2A_MAX_UPLOAD_MB"] = "0.5"
    try:
        big = message({}, files=[("big.pdf", b"x" * (3 * 1024 * 1024), None)])
        r = rpc("SendMessage", big, token())
        assert r.status_code == 413, r.text
        # No length, no entry: the body is a stream of chunks.
        def chunks():
            yield b'{"jsonrpc": "2.0", '
            yield b'"id": "1", "method": "GetTask", "params": {"id": "x"}}'
        r = client().post("/a2a", content=chunks(), headers={
            "Authorization": f"Bearer {token()}", "A2A-Version": "1.0",
            "Content-Type": "application/json"})
        assert r.status_code == 411, r.text
    finally:
        os.environ["A2A_MAX_UPLOAD_MB"] = saved or "50"


def test_rate_limit() -> None:
    middleware._a2a_rate.clear()
    os.environ["A2A_MAX_REQUESTS_PER_MINUTE"] = "3"
    try:
        tok = token("chatty")
        codes = [rpc("GetTask", {"id": "x"}, tok).status_code for _ in range(4)]
        assert codes[:3] == [200, 200, 200] and codes[3] == 429, codes
        # Another calling app is not slowed down by this one.
        assert rpc("GetTask", {"id": "x"}, token("quiet")).status_code == 200
    finally:
        os.environ["A2A_MAX_REQUESTS_PER_MINUTE"] = SETTINGS["A2A_MAX_REQUESTS_PER_MINUTE"]
        middleware._a2a_rate.clear()


def test_a_message_becomes_one_run() -> None:
    fake.reset()
    task = send(message({"country": "Brazil", "scope_bpml": "4.0", "categories": ["sop"]},
                        text="Where does Brazil deviate on credit checks?"))
    assert state(task) == "TASK_STATE_COMPLETED", task
    assert len(fake.requests) == 1
    req = fake.requests[0]
    service = store.get_user_by_username(store.connect(), "a2a-service")
    assert req.user_id == service["id"]
    assert req.country == "Brazil" and req.scope_bpml == "4.0" and req.categories == ["SOP"]
    assert req.question == "Where does Brazil deviate on credit checks?"
    (sid, name, role, raw), = fake.added
    assert req.upload_session == sid and _sessions[sid] == service["id"]
    assert name == "brazil-otc-asis.pdf" and role == "as_is" and raw == PDF
    names = [a["name"] for a in task["artifacts"]]
    assert names == ["as-is-model", "quality-gates", "analysis", "scores"], names
    analysis = next(a for a in task["artifacts"] if a["name"] == "analysis")
    assert analysis["parts"][0]["data"]["headline"] == "Mostly aligned"
    assert "Analysis complete" in status_text(task)
    # The documents are not echoed back on every GetTask.
    got = rpc("GetTask", {"id": task["id"]}, token()).json()["result"]
    assert base64.b64encode(PDF).decode() not in json.dumps(got)


def test_one_key_cannot_read_anothers_task() -> None:
    fake.reset()
    task = send(message({"country": "Chile"}, files=[
        ("template.docx", b"docx", "template"), ("asis.pdf", PDF, None)]))
    assert state(task) == "TASK_STATE_COMPLETED", task
    assert [(n, r) for _, n, r, _ in fake.added] == [("template.docx", "template"),
                                                       ("asis.pdf", "as_is")]
    # Both keys run as the service account, but a task is its own key's.
    assert "error" not in rpc("GetTask", {"id": task["id"]}, token()).json()
    r = rpc("GetTask", {"id": task["id"]}, token("other")).json()
    assert "error" in r, r


def test_refusals_end_rejected() -> None:
    fake.reset()
    fake.mode = "refuse"
    task = send(message({"question": "What is the weather in Paris?"}))
    assert state(task) == "TASK_STATE_REJECTED" and "Out of scope" in status_text(task), task
    fake.reset()
    fake.mode = "bad_request"
    task = send(message({"scope_bpml": "9.9"}))
    assert state(task) == "TASK_STATE_REJECTED" and "does not resolve" in status_text(task), task
    fake.reset()
    bad = {
        "no documents": message({"country": "Brazil"}, files=[]),
        "url part": {"message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": [
            {"url": "http://169.254.169.254/latest/meta-data", "filename": "x.pdf"}]}},
        "bad format": message({}, files=[("payload.exe", b"MZ", None)]),
        "unknown field": message({"country": "Brazil", "user_id": 1}),
        "bad subject": message({"subject": "everything"}),
        "bad role": message({}, files=[("a.pdf", PDF, "boss")]),
        "someone else's session": message({"upload_session": "0123456789ab"}, files=[]),
    }
    for name, params in bad.items():
        task = send(params)
        assert state(task) == "TASK_STATE_REJECTED", f"{name}: {task}"
    assert fake.requests == [] and fake.added == []


def test_a_failed_run_ends_failed_without_internals() -> None:
    fake.reset()
    fake.mode = "fail"
    task = send(message({}))
    assert state(task) == "TASK_STATE_FAILED", task
    text = status_text(task)
    assert "The analysis failed (run ro_" in text and "10.0.0.7" not in text, text


def test_streaming() -> None:
    fake.reset()
    params = message({"country": "Brazil"})
    with client().stream("POST", "/a2a", headers={"A2A-Version": "1.0",
                                                  "Authorization": f"Bearer {token()}"},
                         json={"jsonrpc": "2.0", "id": "s1", "method": "SendStreamingMessage",
                               "params": params}) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        events = [json.loads(line[5:]) for line in r.iter_lines() if line.startswith("data:")]
    results = [e["result"] for e in events]
    kinds = [next(iter(x)) for x in results]
    assert kinds[0] == "task" and "artifactUpdate" in kinds, kinds
    last = results[-1]["statusUpdate"]["status"]["state"]
    assert last == "TASK_STATE_COMPLETED", results[-1]


def test_follow_ups_cancel_and_the_per_app_limit() -> None:
    """On one event loop for the whole test, as uvicorn serves it: a task
    started with returnImmediately keeps running after its request returns,
    which TestClient's loop-per-request would not allow."""
    import httpx

    from backend.api.app import app

    fake.reset()
    fake.mode = "block"

    async def call(c, method, params, tok=None, ok=True):
        r = await c.post("/a2a", headers={"A2A-Version": "1.0",
                                          "Authorization": f"Bearer {tok or token()}"},
                         json={"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method,
                               "params": params})
        body = r.json()
        assert r.status_code == 200, body
        if ok:
            assert "error" not in body, body
            return body["result"]
        return body

    async def until(pred, seconds=5.0):
        end = time.time() + seconds
        while not pred():
            assert time.time() < end, "timed out waiting"
            await asyncio.sleep(0.02)

    def at_once(params):
        params["configuration"] = {"returnImmediately": True}
        return params

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test",
                                     timeout=10) as c:
            first = (await call(c, "SendMessage", at_once(message({}))))["task"]
            await until(lambda: len(fake.requests) == 1)

            # A follow-up on the running task is refused at once, not queued
            # behind the run.
            follow = message({})
            follow["message"]["taskId"] = first["id"]
            try:
                body = await asyncio.wait_for(call(c, "SendMessage", follow, ok=False), 3)
            except asyncio.TimeoutError:
                fake.release.set()  # let the run end so the test can
                raise AssertionError("the follow-up waited for the run") from None
            assert "error" in body and "already has its run" in json.dumps(body), body

            # A second run from the same app, while the first holds its slot.
            second = (await call(c, "SendMessage", message({})))["task"]
            assert state(second) == "TASK_STATE_REJECTED", second
            assert "already has" in status_text(second), second

            # Another app on the same service account has slots of its own.
            other_tok = token("other")
            other = (await call(c, "SendMessage", at_once(message({})), other_tok))["task"]
            assert state(other) != "TASK_STATE_REJECTED", other
            await until(lambda: len(fake.requests) == 2)

            await call(c, "CancelTask", {"id": first["id"]})
            await until(fake.stopped.is_set)
            got = await call(c, "GetTask", {"id": first["id"]})
            assert state(got) == "TASK_STATE_CANCELED", got
            await call(c, "CancelTask", {"id": other["id"]}, other_tok)

            # The slot is free again once the cancelled run has let go of it.
            fake.mode = "ok"
            for _ in range(100):
                third = (await call(c, "SendMessage", message({})))["task"]
                if state(third) != "TASK_STATE_REJECTED":
                    break
                await asyncio.sleep(0.05)
            assert state(third) == "TASK_STATE_COMPLETED", third

    asyncio.run(scenario())


def test_v03_clients_still_work() -> None:
    fake.reset()
    params = {"message": {"messageId": str(uuid.uuid4()), "role": "user", "kind": "message",
                          "parts": [{"kind": "data", "data": {"country": "Brazil"}},
                                    {"kind": "file", "file": {
                                        "name": "asis.pdf", "mimeType": "application/pdf",
                                        "bytes": base64.b64encode(PDF).decode()}}]}}
    r = client().post("/a2a", headers={"Authorization": f"Bearer {token()}"},
                      json={"jsonrpc": "2.0", "id": "c1", "method": "message/send",
                            "params": params})
    body = r.json()
    assert r.status_code == 200 and "error" not in body, body
    assert body["result"]["status"]["state"] == "completed", body
    assert fake.requests and fake.requests[0].country == "Brazil"


def test_evidence_card_is_public() -> None:
    r = client().get("/a2a/evidence/.well-known/agent-card.json")
    assert r.status_code == 200, r.text
    card = r.json()
    assert card["name"] == "Evidence Agent"
    assert card["url"] == "https://spark.example.com/a2a/evidence", card.get("url")
    assert card["skills"][0]["id"] == "investigate-question"
    flow = card["securitySchemes"]["oauth2"]["oauth2SecurityScheme"]["flows"]["clientCredentials"]
    assert flow["tokenUrl"] == TOKEN_URL and list(flow["scopes"]) == ["evidence"], flow


def test_a_question_becomes_one_investigation() -> None:
    fake.reset()
    params = {"message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER",
                          "parts": [{"text": "Where are credit checks done?"}]}}
    r = rpc("SendMessage", params, token("evidence_only"), path="/a2a/evidence")
    body = r.json()
    assert r.status_code == 200 and "error" not in body, body
    task = body["result"]["task"]
    assert state(task) == "TASK_STATE_COMPLETED", task
    assert fake.questions == [("Where are credit checks done?", [], False)], fake.questions
    names = [a["name"] for a in task["artifacts"]]
    assert names == ["answer", "evaluation"], names
    answer = task["artifacts"][0]["parts"][0]["data"]
    assert answer["state"] == "answered" and answer["claims"], answer
    assert status_text(task).strip() == "Credit checks run at order entry.", status_text(task)
    # A data part may restrict the corpus and switch memory on.
    fake.reset()
    task = send({"message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": [
        {"data": {"question": "Which tickets touch 4.5.1.3?", "categories": ["sop"],
                  "memory": True}, "mediaType": "application/json"}]}},
                token("evidence_only"), path="/a2a/evidence")
    assert state(task) == "TASK_STATE_COMPLETED", task
    assert fake.questions == [("Which tickets touch 4.5.1.3?", ["SOP"], True)], fake.questions


def test_evidence_refusals_and_failures() -> None:
    fake.reset()
    bad = {
        "no question": [{"text": "  "}],
        "too short": [{"text": "hi"}],
        "malformed category": [{"data": {"question": "Credit checks?", "categories": ["no such!"]},
                              "mediaType": "application/json"}],
        "unknown field": [{"data": {"question": "Credit checks?", "user_id": 1},
                           "mediaType": "application/json"}],
    }
    for name, parts in bad.items():
        task = send({"message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER",
                                 "parts": parts}}, token(), path="/a2a/evidence")
        assert state(task) == "TASK_STATE_REJECTED", f"{name}: {task}"
    assert fake.questions == []
    fake.mode = "fail"
    task = send({"message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER",
                             "parts": [{"text": "Where are credit checks done?"}]}},
                token(), path="/a2a/evidence")
    text = status_text(task)
    assert state(task) == "TASK_STATE_FAILED" and "10.0.0.7" not in text, task
    fake.reset()


def test_each_agent_has_its_own_switch() -> None:
    saved = os.environ["A2A_EVIDENCE_ENABLED"]
    os.environ["A2A_EVIDENCE_ENABLED"] = ""
    try:
        assert client().get("/a2a/evidence/.well-known/agent-card.json").status_code == 404
        assert rpc("GetTask", {"id": "x"}, token(), path="/a2a/evidence").status_code == 404
        # The Copilot is untouched.
        assert client().get("/a2a/fitgap/.well-known/agent-card.json").status_code == 200
        assert client().get("/.well-known/agent-card.json").status_code == 200
        assert rpc("GetTask", {"id": "x"}, token()).status_code == 200
        # A key for the switched-off agent alone gets no token.
        r = get_token("evidence_only")
        assert r.status_code == 400 and r.json()["error"] == "invalid_scope", r.text
    finally:
        os.environ["A2A_EVIDENCE_ENABLED"] = saved


def test_the_catalogue_lists_the_live_agents() -> None:
    """/.well-known/ai-catalog.json: where another system finds our agents."""
    r = client().get("/.well-known/ai-catalog.json")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/ai-catalog+json"), r.headers
    doc = r.json()
    assert doc["specVersion"] == "0.9" and doc["host"]["displayName"], doc
    got = {e["identifier"]: e for e in doc["entries"]}
    assert set(got) == {"urn:air:spark.example.com:fitgap", "urn:air:spark.example.com:evidence"}, got
    for name, e in ((i.rsplit(":", 1)[-1], e) for i, e in got.items()):
        assert e["type"] == "application/a2a-agent-card+json"
        assert e["url"] == f"https://spark.example.com/a2a/{name}/.well-known/agent-card.json"
        card = client().get(urlsplit(e["url"]).path).json()
        assert e["displayName"] == card["name"] and e["version"] == card["version"], e
    saved = {k: os.environ[k] for k in ("A2A_ENABLED", "A2A_EVIDENCE_ENABLED")}
    try:
        os.environ["A2A_EVIDENCE_ENABLED"] = ""
        left = client().get("/.well-known/ai-catalog.json").json()["entries"]
        assert [e["displayName"] for e in left] == ["Fit-Gap Copilot"], left
        os.environ["A2A_ENABLED"] = ""
        assert client().get("/.well-known/ai-catalog.json").status_code == 404
    finally:
        os.environ.update(saved)


def test_redaction_across_chunk_boundaries() -> None:
    from backend.agents.guardrails.middleware import RedactContactDetails

    address = "maria.silva@solvay.com"
    pieces = [b"data: first event\r\n\r\ndata: contact " + address[:9].encode(),
              address[9:].encode() + b" today\r\n\r\n", b": ping\r\n\r\n"]

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")]})
        for i, p in enumerate(pieces):
            await send({"type": "http.response.body", "body": p,
                        "more_body": i < len(pieces) - 1})

    out: list[bytes] = []

    async def collect(message):
        if message["type"] == "http.response.body":
            out.append(message["body"])

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    asyncio.run(RedactContactDetails(app)({"type": "http", "path": "/a2a"}, receive, collect))
    text = b"".join(out).decode()
    assert "maria" not in text and "first event" in text and "today" in text, text


TESTS = [
    test_card_is_public_and_readable_by_both_versions,
    test_the_first_address_still_works,
    test_token_endpoint,
    test_switching_a_key_off_renewing_or_deleting_it_ends_its_tokens,
    test_not_mounted_when_misconfigured,
    test_no_token_no_entry,
    test_bad_tokens_are_refused,
    test_account_problems_are_one_sentence,
    test_body_limits,
    test_rate_limit,
    test_a_message_becomes_one_run,
    test_one_key_cannot_read_anothers_task,
    test_refusals_end_rejected,
    test_a_failed_run_ends_failed_without_internals,
    test_streaming,
    test_follow_ups_cancel_and_the_per_app_limit,
    test_v03_clients_still_work,
    test_evidence_card_is_public,
    test_a_question_becomes_one_investigation,
    test_evidence_refusals_and_failures,
    test_each_agent_has_its_own_switch,
    test_the_catalogue_lists_the_live_agents,
    test_redaction_across_chunk_boundaries,
]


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
