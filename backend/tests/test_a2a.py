"""The Fit-Gap Copilot over A2A: the card, the bearer door and the task.

Run: python backend/tests/test_a2a.py

Needs Postgres, but not the corpus, not Ollama and not an Anthropic key:
accounts live in a throwaway database created and dropped here, tokens are
signed with a key made here (its key set is served by a stand-in for the
JWKS fetch), and the Copilot's orchestrator and the upload pipeline are
replaced by stand-ins -- so nothing calls a model and nothing is converted.
What is tested is what the A2A endpoint promises:

  * the Agent Card is public, says where and how to call, and is readable by
    1.0 and 0.3 clients alike; the endpoint is not mounted at all when a
    setting it needs is missing or the public URL is not https;
  * /a2a takes a valid bearer token and nothing else -- not a signed-in
    cookie, not a forged, expired, wrongly scoped, wrongly issued or wrongly
    addressed token;
  * a token naming a person becomes an account only through the allow-list,
    never by a matching name, and never an Admin; what a refused caller is
    told does not say which accounts exist;
  * an unknown signing key does not make the server refetch keys on every
    request;
  * an oversized or length-less body is refused before it is read, and a
    caller sending too many requests is slowed down;
  * a message becomes one Copilot run, owned by the token's account, with the
    documents uploaded under the right role and the text part as question;
  * the run's results come back as artifacts and a completed task, and the
    task's history does not keep the documents' bytes;
  * a request the Copilot refuses ends `rejected`; a run that fails ends
    `failed` without the exception's text;
  * one caller cannot read another's task; one calling app cannot start more
    runs at once than the limit allows, and does not use up another app's
    slots; a follow-up on an existing task is refused at once; a cancelled
    task stops its run;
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

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from backend.auth import bearer, middleware, store
from backend.rag import rag

TEST_DATABASE = "docling_test_a2a"
SCOPE = "spark-spine!t42.fitgap.run"
AUDIENCE = "spark-spine!t42"
ISSUER = "https://test.authentication.eu10.hana.ondemand.com/oauth/token"
ORIGIN = "sap.custom"
_original_base_url = rag.base_url
_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KID = "test-key"
_jwks_fetches: list[str] = []

SETTINGS = {
    "A2A_ENABLED": "1",
    "A2A_PUBLIC_URL": "https://spark.example.com",
    "A2A_JWKS_URL": "https://test.authentication.eu10.hana.ondemand.com/token_keys",
    "A2A_ISSUER": ISSUER,
    "A2A_AUDIENCE": AUDIENCE,
    "A2A_REQUIRED_SCOPE": SCOPE,
    "A2A_TOKEN_URL": ISSUER,
    "A2A_SERVICE_ACCOUNT": "a2a-service",
    # alice@solvay.com is alice; `root@solvay.com` is listed too, but maps to
    # an Admin and must still be refused.
    "A2A_ALLOWED_USERS": f"{ORIGIN}:alice@solvay.com=alice, {ORIGIN}:boss@solvay.com=boss",
    "A2A_MAX_RUNS_PER_CALLER": "1",
    "A2A_MAX_REQUESTS_PER_MINUTE": "1000",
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

    # The key set, as XSUAA's token_keys endpoint would serve it. Everything
    # after the fetch -- the cache, the refresh limit, the signature, expiry,
    # issuer, audience and scope checks -- is bearer.py's own.
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_key.public_key()))
    jwk.update({"kid": KID, "use": "sig", "alg": "RS256"})

    def fetch(url: str) -> dict:
        assert url == SETTINGS["A2A_JWKS_URL"], url
        _jwks_fetches.append(url)
        return {"keys": [jwk]}

    bearer._fetch_jwks = fetch


# --- set-up ---------------------------------------------------------------------

def setup() -> None:
    with _admin_conn() as c:
        c.execute(f'DROP DATABASE IF EXISTS "{TEST_DATABASE}" WITH (FORCE)')
        c.execute(f'CREATE DATABASE "{TEST_DATABASE}"')
    rag.base_url = lambda: _url(TEST_DATABASE)
    rag.close()
    rag._schema_ready = False
    middleware.forget()
    bearer.forget_keys()
    os.environ["ADMIN_USERNAME"] = "root"
    os.environ["ADMIN_PASSWORD"] = "root-password"
    os.environ.update(SETTINGS)
    conn = store.connect()
    store.create_user(conn, "a2a-service", "service-password-1")
    store.create_user(conn, "alice", "alice-password-1")
    store.create_user(conn, "boss", "boss-password-11", "admin")
    bob = store.create_user(conn, "bob", "bob-password-11")
    store.update_user(conn, bob["id"], active=False)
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


def token(*, user: str | None = None, origin: str = ORIGIN, scope: str = SCOPE, key=None,
          expires_in: int = 600, issuer: str = ISSUER, audience: str | None = AUDIENCE,
          client_id: str = "sb-caller!t42", kid: str = KID) -> str:
    now = int(time.time())
    claims = {"iss": issuer, "iat": now, "exp": now + expires_in, "scope": [scope],
              "client_id": client_id}
    if audience is not None:
        claims["aud"] = [client_id, audience]
    if user:
        claims["user_name"] = user
        claims["origin"] = origin
    return jwt.encode(claims, key or _key, algorithm="RS256", headers={"kid": kid})


def rpc(method: str, params: dict, tok: str | None = None, version: str = "1.0"):
    headers = {"A2A-Version": version}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    return client().post("/a2a", json={"jsonrpc": "2.0", "id": str(uuid.uuid4()),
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


def send(params: dict, tok: str | None = None) -> dict:
    r = rpc("SendMessage", params, tok or token())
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
    r = client().get("/.well-known/agent-card.json")
    assert r.status_code == 200, r.text
    card = r.json()
    assert card["name"] == "Fit-Gap Copilot"
    versions = [(i["url"], i["protocolBinding"], i["protocolVersion"])
                for i in card["supportedInterfaces"]]
    assert versions == [("https://spark.example.com/a2a", "JSONRPC", "1.0"),
                        ("https://spark.example.com/a2a", "JSONRPC", "0.3")], versions
    # What a 0.3 client reads.
    assert card["url"] == "https://spark.example.com/a2a", card.get("url")
    assert card["preferredTransport"] == "JSONRPC" and card["protocolVersion"] == "0.3"
    assert card["skills"][0]["id"] == "fit-to-standard"
    flow = card["securitySchemes"]["bearer"]["oauth2SecurityScheme"]["flows"]["clientCredentials"]
    assert flow["tokenUrl"] == ISSUER and SCOPE in flow["scopes"]
    assert card["capabilities"]["streaming"] is True


def test_not_mounted_when_misconfigured() -> None:
    from backend.agents.rollout import a2a

    saved = dict(os.environ)
    try:
        assert a2a.problems() == []
        for name in ("A2A_JWKS_URL", "A2A_ISSUER", "A2A_AUDIENCE", "A2A_REQUIRED_SCOPE",
                     "A2A_PUBLIC_URL"):
            os.environ.pop(name)
            assert any(name in p for p in a2a.problems()), name
            os.environ[name] = saved[name]
        for url, ok in (("http://spark.example.com", False),
                        ("https://spark.example.com/demo/fit-gap-copilot", False),
                        ("http://localhost:8000", True),
                        ("https://spark.example.com/", True)):
            os.environ["A2A_PUBLIC_URL"] = url
            assert (a2a.problems() == []) is ok, (url, a2a.problems())
        os.environ.pop("A2A_AUDIENCE")
        from fastapi import FastAPI

        bare = FastAPI()
        assert a2a.mount(bare) is False
        assert not [r for r in bare.routes if getattr(r, "path", "") in
                    ("/a2a", "/.well-known/agent-card.json")]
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
    cases = {
        "forged": token(key=_other_key),
        "expired": token(expires_in=-120),
        "unscoped": token(scope="spark-spine!t42.other"),
        # Same short name, another application's xsappname.
        "foreign scope": token(scope="evil!t9.fitgap.run"),
        "wrong issuer": token(issuer="https://elsewhere.example.com/oauth/token"),
        "wrong audience": token(audience="other-app!t9"),
        "no audience": token(audience=None),
        # A longer xsappname that merely starts with ours.
        "lookalike audience": token(audience="spark-spine!t420.fitgap"),
        "garbage": "not-a-jwt",
    }
    for name, tok in cases.items():
        r = rpc("SendMessage", message({}), tok)
        assert r.status_code == 401, f"{name}: {r.status_code} {r.text}"
    assert fake.requests == []


def test_audience_as_xsuaa_writes_it() -> None:
    from backend.auth.bearer import audience_ok

    # A real client-credentials token: no bare xsappname in aud.
    assert audience_ok(["uaa", "sb-spark-spine!t42", "spark-spine!t42.fitgap"], AUDIENCE)
    assert audience_ok(["uaa", "spark-spine!t42.fitgap"], AUDIENCE)
    assert audience_ok("spark-spine!t42", AUDIENCE)
    assert not audience_ok(["uaa", "sb-other!t9", "other!t9.fitgap"], AUDIENCE)
    assert not audience_ok(["spark-spine!t420.fitgap", "sb-spark-spine!t420"], AUDIENCE)
    assert not audience_ok(["spark-spine!t42"], "")
    assert not audience_ok(None, AUDIENCE)
    # And through the door: a token whose aud holds only the scope's prefix.
    fake.reset()
    tok = token(audience="spark-spine!t42.fitgap", client_id="sb-caller!t42")
    assert rpc("ListTasks", {}, tok).status_code != 401


def test_people_only_through_the_allow_list() -> None:
    fake.reset()
    refused = {
        # Not listed, though a local account has exactly this name.
        "name collision": token(user="alice"),
        "listed name, other identity provider": token(user="alice@solvay.com", origin="ldap"),
        "listed, but maps to an Admin": token(user="boss@solvay.com"),
        "not listed at all": token(user="mallory@solvay.com"),
    }
    bodies = set()
    for name, tok in refused.items():
        r = rpc("SendMessage", message({}), tok)
        assert r.status_code == 401, f"{name}: {r.status_code} {r.text}"
        bodies.add(r.text)
    # One sentence for every account problem: a valid token learns nothing
    # about which accounts exist.
    assert len(bodies) == 1, bodies
    assert fake.requests == []
    # The service account, too, is refused when it is an Admin.
    saved = os.environ["A2A_SERVICE_ACCOUNT"]
    os.environ["A2A_SERVICE_ACCOUNT"] = "boss"
    try:
        assert rpc("SendMessage", message({}), token()).status_code == 401
    finally:
        os.environ["A2A_SERVICE_ACCOUNT"] = saved


def test_unknown_keys_do_not_cause_a_fetch_per_request() -> None:
    bearer.forget_keys()
    _jwks_fetches.clear()
    for _ in range(20):
        r = rpc("GetTask", {"id": "nope"}, token(kid=f"made-up-{uuid.uuid4().hex[:6]}"))
        assert r.status_code == 401, r.text
    # The first request fetches; the made-up kids that follow within a minute
    # do not fetch again.
    assert len(_jwks_fetches) == 1, _jwks_fetches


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
        tok = token(client_id="sb-chatty!t42")
        codes = [rpc("GetTask", {"id": "x"}, tok).status_code for _ in range(4)]
        assert codes[:3] == [200, 200, 200] and codes[3] == 429, codes
        # Another calling app is not slowed down by this one.
        assert rpc("GetTask", {"id": "x"}, token(client_id="sb-quiet!t42")).status_code == 200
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


def test_a_listed_person_owns_their_run() -> None:
    fake.reset()
    task = send(message({"country": "Chile"}, files=[
        ("template.docx", b"docx", "template"), ("asis.pdf", PDF, None)]),
        token(user="Alice@Solvay.com"))
    assert state(task) == "TASK_STATE_COMPLETED", task
    alice = store.get_user_by_username(store.connect(), "alice")
    assert fake.requests[0].user_id == alice["id"]
    assert [(n, r) for _, n, r, _ in fake.added] == [("template.docx", "template"),
                                                       ("asis.pdf", "as_is")]
    # Another caller cannot read it.
    r = rpc("GetTask", {"id": task["id"]}, token()).json()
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
            other_tok = token(client_id="sb-other!t42")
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
    test_not_mounted_when_misconfigured,
    test_no_token_no_entry,
    test_bad_tokens_are_refused,
    test_audience_as_xsuaa_writes_it,
    test_people_only_through_the_allow_list,
    test_unknown_keys_do_not_cause_a_fetch_per_request,
    test_body_limits,
    test_rate_limit,
    test_a_message_becomes_one_run,
    test_a_listed_person_owns_their_run,
    test_refusals_end_rejected,
    test_a_failed_run_ends_failed_without_internals,
    test_streaming,
    test_follow_ups_cancel_and_the_per_app_limit,
    test_v03_clients_still_work,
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
