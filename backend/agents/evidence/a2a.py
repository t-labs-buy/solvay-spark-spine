"""The Evidence Agent as an A2A agent, for other agents to call.

  GET  /a2a/evidence/.well-known/agent-card.json   what it is and how to call it
  POST /a2a/evidence                               JSON-RPC 2.0, A2A 1.0 and 0.3

One message is one question. The question is the message's text, or the
`question` of a data part, which may also set `categories` (restrict the
corpus, as on the page) and `memory` (let the investigation read and write
what earlier ones concluded). The investigation is the page's own
(backend/api/app.py `evidence_events`), driven through core/live.py, so it
lands in the Evidence Agent's history like one started on the page, owned by
the account the caller's token maps to.

What comes back: a status update as each engine is queried, then the answer
as a JSON artifact `answer` (state, answer, claims with quoted evidence, open
questions, limits) and, when it was scored, an artifact `evaluation`. The task
ends `completed` with the answer's text and the run id, `rejected` when the
question itself is refused (too short, an unknown category), or `failed`
without the exception's text, which stays with the run.

Who may call is settled before this code runs: a token from POST /a2a/token
for a connection key allowed to call `evidence` (backend/auth/oauth.py,
backend/auth/bearer.py). The settings it shares with the Fit-Gap Copilot --
the public URL, the account calls run as -- are in
backend/integrations/inbound.py; its switch is `evidence_enabled`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import uuid
from typing import Any, AsyncIterator

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from a2a.helpers import (get_data_parts, get_text_parts, new_data_part,
                         new_task_from_user_message, new_text_part)
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.routes import (add_a2a_routes_to_fastapi, create_agent_card_routes,
                               create_jsonrpc_routes)
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import a2a_pb2 as pb

from backend.agents.rollout.a2a import (AccountContextBuilder, CopilotRequestHandler,
                                        _account, _caller, security)
from backend.auth.middleware import EVIDENCE_CARD_PATH, EVIDENCE_PREFIX
from backend.integrations import inbound

log = logging.getLogger(__name__)

SKILL_ID = "investigate-question"
CARD_PATH = EVIDENCE_CARD_PATH
ENDPOINT_PATH = EVIDENCE_PREFIX
MOUNTED = False


def enabled() -> bool:
    return inbound.switched_on("evidence")


def problems() -> list[str]:
    return inbound.problems()


def live() -> bool:
    return enabled() and not problems()


def _max_runs_per_caller() -> int:
    return max(1, int(os.environ.get("A2A_MAX_RUNS_PER_CALLER", "2")))


# --- the card -------------------------------------------------------------------

def build_card() -> pb.AgentCard:
    base = inbound.get("public_url").rstrip("/")
    endpoint = f"{base}{EVIDENCE_PREFIX}"
    schemes, required = security(base, "evidence", "Ask the Evidence Agent questions")
    return pb.AgentCard(
        name="Evidence Agent",
        description=(
            "Answers questions about the Solvay SPARK S/4HANA programme (Lead-to-Cash) from its "
            "document corpus and knowledge graph. Every claim carries the evidence it rests on, "
            "quoted verbatim from a named document, and a support score. Says what the corpus "
            "does not settle, and who could settle it."),
        version="1.0.0",
        supported_interfaces=[
            pb.AgentInterface(url=endpoint, protocol_binding="JSONRPC", protocol_version="1.0"),
            pb.AgentInterface(url=endpoint, protocol_binding="JSONRPC", protocol_version="0.3"),
        ],
        provider=pb.AgentProvider(
            organization=os.environ.get("A2A_PROVIDER", "Solvay Spark Spine"), url=base),
        capabilities=pb.AgentCapabilities(streaming=True, push_notifications=False),
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["application/json", "text/plain"],
        skills=[pb.AgentSkill(
            id=SKILL_ID,
            name="Investigate a question",
            description=(
                "Send the question as a text part, or as a data part {question, categories, "
                "memory}: categories restricts the corpus (empty means all), memory lets the "
                "investigation use what earlier ones found. Takes a minute or two; stream it, "
                "or poll GetTask. The answer comes back as the JSON artifact `answer`."),
            tags=["sap", "s4hana", "evidence", "lead-to-cash", "knowledge-graph"],
            examples=["Which tickets are linked to process 4.5.1.3?",
                      "What does the template require for credit checks in order-to-cash?"],
            input_modes=["text/plain", "application/json"],
            output_modes=["application/json", "text/plain"],
        )],
        security_schemes=schemes,
        security_requirements=required,
    )


# --- what a message asks -------------------------------------------------------------

class Ask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(default="", max_length=2000)
    categories: list[str] = Field(default_factory=list)
    memory: bool = False


class Refused(Exception):
    """The request itself is wrong: the task ends `rejected`, with this text."""


def read_ask(message: pb.Message) -> Ask:
    from backend.rag import rag

    data = [d for d in get_data_parts(message.parts) if isinstance(d, dict)]
    if len(data) > 1:
        raise Refused("Send the question's parameters in one data part, not several.")
    try:
        ask = Ask(**(data[0] if data else {}))
    except ValidationError as exc:
        problems_ = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'data'}: {e['msg']}"
                              for e in exc.errors())
        raise Refused(f"The data part is not valid: {problems_}.") from None
    text = "\n".join(t.strip() for t in get_text_parts(message.parts) if t.strip())
    if text and not ask.question.strip():
        ask.question = text
    ask.question = ask.question.strip()
    if len(ask.question) < 3:
        raise Refused("Send the question as a text part, or as `question` in a data part.")
    if len(ask.question) > 2000:
        raise Refused("The question is longer than 2,000 characters.")
    try:
        ask.categories = [rag.check_category(c) for c in ask.categories]
    except ValueError as exc:
        raise Refused(str(exc)) from None
    return ask


# --- the executor -----------------------------------------------------------------

class EvidenceExecutor(AgentExecutor):
    def __init__(self) -> None:
        self._stops: dict[str, threading.Event] = {}
        self._active: dict[str, int] = {}
        self._lock = threading.Lock()

    # As for the Copilot: each investigation costs model tokens, so one
    # calling app may only run a few at once.
    def _claim(self, caller: str) -> bool:
        with self._lock:
            if self._active.get(caller, 0) >= _max_runs_per_caller():
                return False
            self._active[caller] = self._active.get(caller, 0) + 1
            return True

    def _release(self, caller: str) -> None:
        with self._lock:
            left = self._active.get(caller, 0) - 1
            if left > 0:
                self._active[caller] = left
            else:
                self._active.pop(caller, None)

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        message = context.message
        if context.current_task is not None:
            return  # follow-ups are refused by the request handler
        task = new_task_from_user_message(message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)

        def say(text: str, data: dict | None = None) -> pb.Message:
            parts = [new_text_part(text)]
            if data is not None:
                parts.append(new_data_part(data, "application/json"))
            return updater.new_agent_message(parts)

        account = _account(context)
        if account is None:
            await updater.reject(say("Unauthorized."))
            return
        try:
            ask = read_ask(message)
        except Refused as exc:
            await updater.reject(say(str(exc)))
            return
        caller = _caller(context)
        if not self._claim(caller):
            await updater.reject(say(f"This caller already has {_max_runs_per_caller()} "
                                     "investigations running; wait for one to finish."))
            return
        stop = threading.Event()
        self._stops[task.id] = stop
        try:
            await self._run(ask, account, updater, say, stop)
        except asyncio.CancelledError:
            stop.set()
            raise
        finally:
            self._stops.pop(task.id, None)
            self._release(caller)

    async def _run(self, ask: Ask, account: dict, updater: TaskUpdater, say,
                   stop: threading.Event) -> None:
        run_id = f"ev_{uuid.uuid4().hex[:10]}"
        await updater.start_work(say(f"Investigation {run_id} started", {"run_id": run_id}))
        answer: dict | None = None
        async for event, data in self._follow(ask, account, run_id, stop):
            if event == "tool_call":
                summary = data.get("summary") or data.get("tool") or "a tool"
                await updater.start_work(say(f"{data.get('engine') or 'tool'}: {summary}"))
            elif event == "evaluation":
                await updater.add_artifact([new_data_part(data, "application/json")],
                                           name="evaluation", last_chunk=True)
            elif event == "answer":
                await updater.add_artifact([new_data_part(data, "application/json")],
                                           name="answer", last_chunk=True)
                answer = data
            elif event == "error":
                if stop.is_set():
                    await updater.cancel(say("Stopped at the caller's request."))
                else:
                    # An exception's text can name internals; it stays with
                    # the run, which the caller can ask about by its id.
                    log.warning("A2A investigation %s failed: %s", run_id, data.get("message"))
                    await updater.failed(say(
                        f"The investigation failed (run {run_id}). The application's Evidence "
                        "Agent history has the details.", {"run_id": run_id}))
                return
        if answer is None:
            await updater.failed(say("The investigation ended without an answer.",
                                     {"run_id": run_id}))
            return
        await updater.complete(say(answer.get("answer") or "No answer.",
                                   {"run_id": run_id, "state": answer.get("state")}))

    async def _follow(self, ask: Ask, account: dict, run_id: str, stop: threading.Event
                      ) -> AsyncIterator[tuple[str, Any]]:
        """Start the investigation on core/live.py, as the page does, and hand
        its events to the event loop as they arrive."""
        from backend.api.app import evidence_events
        from backend.core import live as live_runs
        from backend.core import tracing

        def start():
            tracing.USER.set(account["username"])
            events = evidence_events(ask.question, False, ask.categories, ask.memory,
                                     account, run_id, stop)
            return live_runs.start("evidence", events, account["id"], stop, run_id=run_id)

        live = await asyncio.to_thread(start)
        loop = asyncio.get_running_loop()
        inbox: asyncio.Queue = asyncio.Queue()

        def put(item) -> None:
            try:
                loop.call_soon_threadsafe(inbox.put_nowait, item)
            except RuntimeError:
                pass  # the loop is gone; the run carries on and is recorded

        def pump() -> None:
            try:
                for event, data in live.follow():
                    if event != live_runs.PING:
                        put((event, data))
            finally:
                put(None)

        threading.Thread(target=pump, daemon=True, name="evidence-a2a").start()
        while (item := await inbox.get()) is not None:
            yield item

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        task_id = context.task_id or (task.id if task else "")
        stop = self._stops.get(task_id)
        if stop is not None:
            stop.set()
        context_id = context.context_id or (task.context_id if task else "")
        updater = TaskUpdater(event_queue, task_id, context_id)
        await updater.cancel(updater.new_agent_message([new_text_part(
            "Stopped at the caller's request.")]))


# --- mounting -------------------------------------------------------------------

async def _fresh_card(_copy: pb.AgentCard) -> pb.AgentCard:
    return build_card()


def mount(app) -> bool:
    wrong = problems()
    if wrong:
        log.error("The Evidence Agent's A2A endpoint is NOT mounted: %s.", "; ".join(wrong))
        return False
    card = build_card()
    handler = CopilotRequestHandler(
        agent_executor=EvidenceExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=card,
        follow_up=("This task already has its answer. Send a new message without a taskId "
                   "to ask another question."),
    )
    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(card, card_modifier=_fresh_card,
                                                   card_url=CARD_PATH,
                                                   cache_control="public, max-age=60"),
        jsonrpc_routes=create_jsonrpc_routes(
            handler, rpc_url=EVIDENCE_PREFIX, context_builder=AccountContextBuilder(),
            enable_v0_3_compat=True),
    )
    global MOUNTED
    MOUNTED = True
    return True


__all__ = ["build_card", "mount", "live", "enabled", "problems", "EvidenceExecutor", "Ask",
           "read_ask", "SKILL_ID", "CARD_PATH", "ENDPOINT_PATH"]
