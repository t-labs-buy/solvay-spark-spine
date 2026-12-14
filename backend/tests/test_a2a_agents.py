"""The A2A client for other agents (backend/integrations/a2a_agents.py).

A stand-in knowledge agent, built from the same a2a-sdk server pieces the
Copilot's own endpoint uses, is served in-process over httpx's ASGI transport,
and a fake XSUAA token endpoint over a mock transport. No network, no
database, no model calls.

    python backend/tests/test_a2a_agents.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import httpx  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

from a2a.helpers import get_text_parts, new_task_from_user_message, new_text_part  # noqa: E402
from a2a.server.agent_execution import AgentExecutor, RequestContext  # noqa: E402
from a2a.server.events import EventQueue  # noqa: E402
from a2a.server.request_handlers import DefaultRequestHandler  # noqa: E402
from a2a.server.routes import (add_a2a_routes_to_fastapi, create_agent_card_routes,  # noqa: E402
                               create_jsonrpc_routes)
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater  # noqa: E402
from a2a.types import a2a_pb2 as pb  # noqa: E402

from backend.agents.fitgap import tools as ftools  # noqa: E402
from backend.integrations import a2a_agents as ka  # noqa: E402
from backend.integrations import settings as ka_settings  # noqa: E402

# No database here: the store is a dict. `knowledge_agent` comes from the
# environment, like an installation set up through .env; other connections are
# "stored" rows. The real store is tested in test_integration_settings.py.
STORED: dict[str, tuple[dict, str | None]] = {}
ka_settings.names = lambda: sorted(STORED)
ka_settings.load = lambda name: (*STORED.get(name, ({}, None)), {})
ka_settings.forget = lambda: None
TOOL = "a2a_knowledge_agent"


def KA():
    return ka.get("knowledge_agent")

HOST = "ka.test"
GOOD = "good-token"
ENV = {
    "KNOWLEDGE_AGENT_ENABLED": "1",
    "KNOWLEDGE_AGENT_CARD_URL": f"https://{HOST}/.well-known/agent-card.json",
    "KNOWLEDGE_AGENT_TOKEN_URL": "https://auth.test/oauth/token",
    "KNOWLEDGE_AGENT_CLIENT_ID": "sb-caller!t1",
    "KNOWLEDGE_AGENT_CLIENT_SECRET": "s3cret",
    "KNOWLEDGE_AGENT_MAX_CALLS": "2",
}

# What the stand-in does, per test.
state = {"endpoint": f"https://{HOST}/a2a", "reply": "Credit checks in Brazil run in FSCM.",
         "fail": False, "token_calls": 0, "issued": GOOD, "seen_auth": []}


class Executor(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task or new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)
        question = " ".join(get_text_parts(context.message.parts))
        if state["fail"]:
            await updater.failed(updater.new_agent_message([new_text_part("index offline")]))
            return
        await updater.add_artifact([new_text_part(f"{state['reply']} (q: {question})")],
                                   name="answer", last_chunk=True)
        await updater.complete()

    async def cancel(self, context, event_queue) -> None:  # pragma: no cover
        pass


def card() -> pb.AgentCard:
    return pb.AgentCard(
        name="Knowledge Agent", description="stand-in", version="1.0.0",
        supported_interfaces=[pb.AgentInterface(url=state["endpoint"], protocol_binding="JSONRPC",
                                                protocol_version="1.0")],
        capabilities=pb.AgentCapabilities(streaming=False),
        default_input_modes=["text/plain"], default_output_modes=["text/plain"],
        skills=[pb.AgentSkill(id="ask", name="ask", description="answers", tags=["kb"])])


def build_app() -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def bearer(request: Request, call_next):
        if request.url.path == "/a2a":
            got = request.headers.get("authorization", "")
            state["seen_auth"].append(got)
            if got != f"Bearer {GOOD}":
                return JSONResponse({"error": "unauthorized"}, status_code=401)
        else:
            state["seen_auth"].append("card:" + request.headers.get("authorization", ""))
        return await call_next(request)

    c = card()
    handler = DefaultRequestHandler(agent_executor=Executor(), task_store=InMemoryTaskStore(),
                                    agent_card=c)
    add_a2a_routes_to_fastapi(app, agent_card_routes=create_agent_card_routes(c),
                              jsonrpc_routes=create_jsonrpc_routes(handler, rpc_url="/a2a"))
    return app


def token_endpoint(request: httpx.Request) -> httpx.Response:
    state["token_calls"] += 1
    if request.headers.get("authorization", "") == "":
        return httpx.Response(401)
    if b"grant_type=client_credentials" not in request.content:
        return httpx.Response(400)
    return httpx.Response(200, json={"access_token": state["issued"], "expires_in": 43199})


def reset(**changes) -> None:
    state.update({"endpoint": f"https://{HOST}/a2a", "reply": "Credit checks in Brazil run in FSCM.",
                  "fail": False, "token_calls": 0, "issued": GOOD, "seen_auth": []}, **changes)
    ka.forget()
    STORED.clear()
    ka.TRANSPORT = httpx.ASGITransport(app=build_app())
    ka.TOKEN_TRANSPORT = httpx.MockTransport(token_endpoint)


def session() -> ftools.Session:
    return ftools.Session()


# --- tests ------------------------------------------------------------------------


def test_off_without_settings() -> None:
    saved = os.environ.pop("KNOWLEDGE_AGENT_CLIENT_SECRET")
    try:
        assert not KA().enabled()
        assert ka.definitions(session()) == []
        assert ka.ask(session(), TOOL, "anything at all", "r").get("gated")
    finally:
        os.environ["KNOWLEDGE_AGENT_CLIENT_SECRET"] = saved
    os.environ["KNOWLEDGE_AGENT_ENABLED"] = "0"
    try:
        assert ka.definitions(session()) == []
    finally:
        os.environ["KNOWLEDGE_AGENT_ENABLED"] = "1"


def test_http_urls_refused() -> None:
    saved = os.environ["KNOWLEDGE_AGENT_CARD_URL"]
    os.environ["KNOWLEDGE_AGENT_CARD_URL"] = "http://ka.example.com/.well-known/agent-card.json"
    try:
        assert any("https" in p for p in KA().problems())
    finally:
        os.environ["KNOWLEDGE_AGENT_CARD_URL"] = saved


def test_offered_and_answers() -> None:
    reset()
    s = session()
    assert [d["name"] for d in ka.definitions(s)] == [TOOL]
    out = ka.ask(s, TOOL, "How do credit checks work in Brazil?", "corpus had nothing",
                 context={"country": "Brazil", "bpml_code": "4.5.1"})
    assert "error" not in out, out
    rec = out["results"][0]
    assert rec["chunk_id"] == "A2A:1" and rec["external"]
    assert "FSCM" in rec["text"] and "Brazil" in rec["text"]
    # recorded for the verifier, like a web page
    assert s.retrieved["A2A:1"]["full_text"] == rec["text"]
    assert s.retrieved["A2A:1"]["category"] == "A2A"
    # the token went to the endpoint, and never to the card URL
    assert f"Bearer {GOOD}" in state["seen_auth"]
    assert "card:" in state["seen_auth"], state["seen_auth"]
    assert not any(a.startswith("card:Bearer") for a in state["seen_auth"])


def test_dispatch_through_fitgap_tools() -> None:
    reset()
    s = session()
    fn = ftools.DISPATCH[TOOL]
    args = {"question": "What does the knowledge base say about dunning?", "reason": "gap"}
    out = fn(s, **args)
    assert out["results"], out
    assert ftools.describe_sources(TOOL, args, out, s)["kind"] == "a2a"
    assert "answer" in ftools.summarise(TOOL, args, out)
    from backend.agents.fitgap import trace
    t = trace.of(TOOL, args, out, s)
    assert t and t["hits"][0]["chunk_id"] == "A2A:1" and t["query"].startswith("What does")


def test_token_cached() -> None:
    reset()
    s = session()
    ka.ask(s, TOOL, "first question here", "r")
    ka.ask(s, TOOL, "second question here", "r")
    assert state["token_calls"] == 1, state["token_calls"]


def test_budget() -> None:
    reset()
    s = session()
    ka.ask(s, TOOL, "one question", "r")
    ka.ask(s, TOOL, "two questions", "r")
    third = ka.ask(s, TOOL, "three questions", "r")
    assert third.get("gated") and "budget" in third["error"]


def test_gates() -> None:
    reset()
    assert ka.ask(session(), TOOL, "mail maria.silva@solvay.com about it", "r").get("gated")
    assert ka.ask(session(), TOOL, "x" * 1200, "r").get("gated")
    held = ftools.Session(holdout=True)
    assert ka.definitions(held) == [] and ka.ask(held, TOOL, "a fine question", "r").get("gated")


def test_card_pointing_elsewhere_refused() -> None:
    reset(endpoint="https://evil.test/a2a")
    out = ka.ask(session(), TOOL, "a fine question", "r")
    assert "evil.test" in out.get("error", ""), out
    assert not any(a == f"Bearer {GOOD}" for a in state["seen_auth"])


def test_bad_token_is_a_clean_error() -> None:
    reset(issued="wrong-token")
    out = ka.ask(session(), TOOL, "a fine question", "r")
    assert "refused our token" in out.get("error", ""), out
    assert "knowledge_agent" not in ka._tokens  # forgotten, so the next call fetches a fresh one


def test_failed_task() -> None:
    reset(fail=True)
    out = ka.ask(session(), TOOL, "a fine question", "r")
    assert out.get("error", "").startswith("knowledge agent ended failed"), out


def test_reply_contact_details_masked_and_capped() -> None:
    reset(reply="Ask finance at fin.team@solvay.com. " + "word " * 5000)
    out = ka.ask(session(), TOOL, "who owns credit?", "r")
    text = out["results"][0]["text"]
    assert "solvay.com" not in text
    assert out["truncated"] and len(text) == 12000


def test_works_inside_a_running_loop() -> None:
    import asyncio

    reset()

    async def inside():
        return ka.ask(session(), TOOL, "asked from async code", "r")

    assert asyncio.run(inside())["results"]


def test_check_reports_each_step() -> None:
    reset()
    ok = ka.check(KA())
    assert ok["ok"] and [s["step"] for s in ok["steps"]] == ["settings", "token", "card"], ok
    assert ok["card"]["name"] == "Knowledge Agent"
    asked = ka.check(KA(), "what do you know?")
    assert asked["ok"] and "FSCM" in asked["answer"]
    reset(issued="wrong-token")
    bad = ka.check(KA(), "what do you know?")
    assert not bad["ok"] and bad["steps"][-1]["step"] == "message", bad
    reset(endpoint="https://evil.test/a2a")
    elsewhere = ka.check(KA())
    assert elsewhere["steps"][-1] == {"step": "card", "ok": False,
                                      "detail": elsewhere["steps"][-1]["detail"]}
    assert "evil.test" in elsewhere["steps"][-1]["detail"]


def stored(conn_id: str, **values) -> None:
    base = {"enabled": True, "name": conn_id.replace("_", " ").title(),
            "card_url": f"https://{HOST}/.well-known/agent-card.json",
            "token_url": "https://auth.test/oauth/token", "client_id": "sb-other!t2"}
    STORED[conn_id] = ({**base, **values}, "other-secret")


def test_many_connections_many_tools() -> None:
    reset()
    stored("pricing_agent", description="list prices and discounts", max_calls=1)
    s = session()
    defs = {d["name"]: d for d in ka.definitions(s)}
    assert set(defs) == {TOOL, "a2a_pricing_agent"}, defs.keys()
    assert "list prices and discounts" in defs["a2a_pricing_agent"]["description"]
    # each through the agents' own DISPATCH, with a budget of its own
    first = ftools.DISPATCH.get("a2a_pricing_agent")(s, question="price of item 4711?", reason="r")
    assert first["results"] and first["agent"] == "Pricing Agent", first
    second = ftools.DISPATCH.get("a2a_pricing_agent")(s, question="and item 4712?", reason="r")
    assert second.get("gated") and "budget" in second["error"]
    assert ftools.DISPATCH.get(TOOL)(s, question="still have budget here", reason="r")["results"]
    assert list(s.retrieved) == ["A2A:1", "A2A:2"]
    assert ftools.OBSERVATION_TYPE.get("a2a_pricing_agent") == "retriever"
    from backend.agents.rollout import tools as rtools
    assert rtools.ENGINE_OF.get("a2a_pricing_agent") == "a2a"
    assert ftools.DISPATCH.get("not_a_tool") is None


def test_unknown_or_disabled_connection_is_refused() -> None:
    reset()
    stored("off_agent", enabled=False)
    s = session()
    assert "a2a_off_agent" not in [d["name"] for d in ka.definitions(s)]
    assert ka.ask(s, "a2a_off_agent", "a fine question", "r").get("gated")
    assert ka.ask(s, "a2a_nobody", "a fine question", "r").get("gated")


def test_env_belongs_to_the_knowledge_agent_only() -> None:
    reset()
    STORED["other"] = ({"enabled": True}, None)
    other = ka.get("other")
    assert other.get("card_url") == "" and other.client_secret() == ""
    assert "card url is not set" in other.problems()
    # a saved value wins over the environment, field by field
    STORED["knowledge_agent"] = ({"max_calls": 7}, None)
    k = ka.get("knowledge_agent")
    assert k.get("max_calls") == 7 and k.source("max_calls") == "admin"
    assert k.get("card_url") == ENV["KNOWLEDGE_AGENT_CARD_URL"] and k.source("card_url") == "env"
    assert k.source("client_secret") == "env"


def test_slug() -> None:
    assert ka.slug("Pricing Agent (EU)") == "pricing_agent_eu"
    assert ka.slug("2nd brain") == "agent_2nd_brain"


TESTS = [test_check_reports_each_step, test_off_without_settings, test_http_urls_refused, test_offered_and_answers,
         test_dispatch_through_fitgap_tools, test_token_cached, test_budget, test_gates,
         test_card_pointing_elsewhere_refused, test_bad_token_is_a_clean_error, test_failed_task,
         test_reply_contact_details_masked_and_capped, test_works_inside_a_running_loop,
         test_many_connections_many_tools, test_unknown_or_disabled_connection_is_refused,
         test_env_belongs_to_the_knowledge_agent_only, test_slug]


def main() -> int:
    saved = {k: os.environ.get(k) for k in ENV}
    os.environ.update(ENV)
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
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        ka.TRANSPORT = ka.TOKEN_TRANSPORT = None
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
