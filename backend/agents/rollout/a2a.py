"""The Fit-Gap Copilot as an A2A agent, for other agents to call.

A2A (Agent2Agent, a2a-protocol.org) is an open protocol for one agent to find
another, hand it a task and follow the task to its result. This module puts
the Copilot behind it, so an agent built elsewhere -- an app on SAP BTP,
Copilot Studio, anything with an A2A client -- can run a Fit-to-Standard
analysis without knowing this application's own API or its session cookie.

Two routes, mounted by `mount(app)` only when A2A_ENABLED is set:

  GET  /.well-known/agent-card.json   what the Copilot is and how to call it;
                                      public, as discovery needs it to be
  POST /a2a                           JSON-RPC 2.0: SendMessage,
                                      SendStreamingMessage, GetTask, CancelTask,
                                      ... (A2A 1.0, with the 0.3 method names
                                      `message/send` etc. accepted too)

Nothing here analyses anything. One message becomes one call of
`orchestrator.run()`, driven through core/live.py exactly as the page drives
it, so a run started over A2A is the same run: same guardrails, same quality
gates, same history entry, same owner. What this module adds is translation:

  in   a DataPart with the run's parameters (the fields of RolloutRun in
       app.py), any TextPart as the question, and any file parts as the
       documents to analyse -- uploaded into a fresh session first, as
       POST /api/uploads would;
  out  status updates for each stage, the As-Is model, the quality gates,
       the analysis and the scores as JSON artifacts, and a final state:
       completed, rejected (the request itself was refused) or failed.

Who is calling was settled before this code runs: the A2A path takes only a
bearer token (backend/auth/bearer.py), which middleware.RequireUser turns into
one of this application's accounts. That account owns the upload session, the
run and the A2A task, so one caller can neither read nor cancel another's.

Entries the Copilot produces are proposals for a workshop, as on the page.
The task ends at `completed` with them; deciding on them stays with the
people in the application (POST /api/rollout/runs/{id}/decisions).
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from a2a.auth.user import User
from a2a.helpers import (get_data_parts, get_text_parts, new_data_part,
                         new_task_from_user_message, new_text_part)
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import (DefaultServerCallContextBuilder, add_a2a_routes_to_fastapi,
                               create_agent_card_routes, create_jsonrpc_routes)
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import a2a_pb2 as pb
from a2a.utils.errors import UnsupportedOperationError

from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH
from backend.auth.middleware import A2A_PREFIX
from backend.integrations import inbound

log = logging.getLogger(__name__)

SKILL_ID = "fit-to-standard"
# Mirrors RolloutRun's limits in app.py.
_MAX_CONTEXT = 4000


def enabled() -> bool:
    return inbound.enabled()


def _public_url() -> str:
    return inbound.get("public_url").rstrip("/")


def problems() -> list[str]:
    """What stops the endpoint from being mounted. Every setting the token
    check needs, and a public URL a caller can actually reach: a card that
    advertised localhost, or a scope no token can satisfy, would send callers
    somewhere that cannot work."""
    from backend.auth import bearer

    out = [f"{k} is not set" for k in bearer.missing_settings()]
    url = _public_url()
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
    return out


def _max_upload_bytes() -> int:
    return int(float(os.environ.get("A2A_MAX_UPLOAD_MB", "50")) * 1024 * 1024)


def _max_runs_per_caller() -> int:
    return max(1, int(os.environ.get("A2A_MAX_RUNS_PER_CALLER", "2")))


# --- the card -------------------------------------------------------------------

def build_card() -> pb.AgentCard:
    """What a caller reads before it sends anything. Built from the
    environment, so the same image serves the right URL wherever it runs."""
    from backend.auth import bearer

    base = _public_url()
    scope = bearer.required_scope()
    token_url = inbound.get("token_url")
    if token_url:
        scheme = pb.SecurityScheme(oauth2_security_scheme=pb.OAuth2SecurityScheme(
            description="An XSUAA token, e.g. from a BTP Destination with OAuth2ClientCredentials "
                        "or OAuth2UserTokenExchange.",
            flows=pb.OAuthFlows(client_credentials=pb.ClientCredentialsOAuthFlow(
                token_url=token_url,
                scopes={scope: "Start and follow Fit-Gap Copilot analyses"}))))
    else:
        scheme = pb.SecurityScheme(http_auth_security_scheme=pb.HTTPAuthSecurityScheme(
            description=f"A JWT carrying the scope {scope}.",
            scheme="Bearer", bearer_format="JWT"))
    documents = ["application/pdf",
                 "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                 "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                 "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"]
    return pb.AgentCard(
        name="Fit-Gap Copilot",
        description=(
            "Compares a country's As-Is process documentation (or an SAP Best Practice document) "
            "with the Global Template and SAP Best Practice, and returns the As-Is model, rated "
            "deviations with quoted evidence, quality-gate results and alignment scores. Results "
            "are proposals for a Fit-to-Standard workshop, not decisions."),
        version="1.0.0",
        # The same endpoint twice: 1.0 first, as the preferred one, and 0.3 so
        # that the card carries the top-level url/preferredTransport/
        # protocolVersion fields older clients look for.
        supported_interfaces=[
            pb.AgentInterface(url=f"{base}{A2A_PREFIX}", protocol_binding="JSONRPC",
                              protocol_version="1.0"),
            pb.AgentInterface(url=f"{base}{A2A_PREFIX}", protocol_binding="JSONRPC",
                              protocol_version="0.3"),
        ],
        provider=pb.AgentProvider(
            organization=os.environ.get("A2A_PROVIDER", "Solvay Spark Spine"), url=base),
        capabilities=pb.AgentCapabilities(streaming=True, push_notifications=False),
        default_input_modes=["application/json", "text/plain", *documents],
        default_output_modes=["application/json", "text/plain"],
        skills=[pb.AgentSkill(
            id=SKILL_ID,
            name="Fit-to-Standard analysis",
            description=(
                "Send one message with: a data part {country, scope_bpml, subject, sap_release, "
                "gt_version, country_context, question, categories, upload_session, "
                "document_role}; the documents as file parts (each may set metadata.role to "
                "as_is, template, sap_bp, localization or other; the default is the subject's "
                "own role); optionally a text part as the question. Takes a few minutes; "
                "stream it, or poll GetTask."),
            tags=["sap", "fit-gap", "fit-to-standard", "rollout", "global-template"],
            examples=["Compare Brazil's order-to-cash As-Is with Global Template process 4.0",
                      "Where does the attached SAP Best Practice document drift from the template?"],
            input_modes=["application/json", "text/plain", *documents],
            output_modes=["application/json", "text/plain"],
        )],
        security_schemes={"bearer": scheme},
        security_requirements=[pb.SecurityRequirement(
            schemes={"bearer": pb.StringList(list=[scope] if token_url else [])})],
    )


# --- who is calling -------------------------------------------------------------

class AccountUser(User):
    """The account the middleware resolved from the bearer token, as the SDK
    sees it. `user_name` is what the task store files tasks under, so it is
    the account id -- stable, and not something a caller can choose.
    `caller` is the OAuth client the token was issued to, which is what the
    run limit counts: every client-credentials caller shares one account."""

    def __init__(self, account: dict | None, caller: str = ""):
        self.account = account
        self.caller = caller or (f"account:{account['id']}" if account else "")

    @property
    def is_authenticated(self) -> bool:
        return self.account is not None

    @property
    def user_name(self) -> str:
        return f"account:{self.account['id']}" if self.account else ""


class AccountContextBuilder(DefaultServerCallContextBuilder):
    def build_user(self, request) -> User:
        return AccountUser(getattr(request.state, "user", None),
                           getattr(request.state, "a2a_client", ""))


def _account(context: RequestContext) -> dict | None:
    user = context.call_context.user if context.call_context else None
    return getattr(user, "account", None)


def _caller(context: RequestContext) -> str:
    user = context.call_context.user if context.call_context else None
    return getattr(user, "caller", "")


# --- what a message asks for --------------------------------------------------

class Ask(BaseModel):
    """The data part of a message. RolloutRun's fields, plus the role to give
    attached files that do not name their own."""

    model_config = ConfigDict(extra="forbid")

    scope_bpml: str = ""
    subject: str = "country_as_is"
    country: str = Field(default="", max_length=80)
    country_context: str = Field(default="", max_length=_MAX_CONTEXT)
    sap_release: str = Field(default="", max_length=200)
    gt_version: str = Field(default="", max_length=120)
    question: str | None = None
    upload_session: str = ""
    categories: list[str] = Field(default_factory=list)
    document_role: str = ""


class Refused(Exception):
    """The request itself is wrong: the task ends `rejected`, with this text."""


def _read_ask(message: pb.Message) -> Ask:
    data = [d for d in get_data_parts(message.parts) if isinstance(d, dict)]
    if len(data) > 1:
        raise Refused("Send the run's parameters in one data part, not several.")
    try:
        ask = Ask(**(data[0] if data else {}))
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'data'}: {e['msg']}"
                             for e in exc.errors())
        raise Refused(f"The data part is not valid: {problems}.") from None
    text = "\n".join(t.strip() for t in get_text_parts(message.parts) if t.strip())
    if text and not (ask.question or "").strip():
        ask.question = text
    return ask


def _files(message: pb.Message, default_role: str) -> list[tuple[str, bytes, str]]:
    """(name, bytes, role) for every file part. URL parts are refused: this
    server would have to fetch an address a caller chose, from inside the
    network it runs in."""
    from backend.api.app import ACCEPTED
    from backend.core import uploads

    out: list[tuple[str, bytes, str]] = []
    total = 0
    for part in message.parts:
        if part.HasField("url"):
            raise Refused("File parts by URL are not accepted; send the document's bytes "
                          "(a `raw` part) instead.")
        if not part.HasField("raw"):
            continue
        name = Path(part.filename or "").name
        if not Path(name).suffix and part.media_type:
            name = (name or "document") + (mimetypes.guess_extension(part.media_type) or "")
        name = name or "document"
        if name.startswith((".", "~$")):
            raise Refused(f"'{name}' is not a document name this server accepts.")
        if Path(name).suffix.lower() not in ACCEPTED:
            raise Refused(f"'{name}': unsupported format. Expected one of {sorted(ACCEPTED)}; "
                          "give each file part a filename with its extension.")
        role = default_role
        if part.HasField("metadata") and "role" in part.metadata.fields:
            role = part.metadata.fields["role"].string_value
        try:
            role = uploads.check_role(role)
        except ValueError as exc:
            raise Refused(f"'{name}': {exc}") from None
        total += len(part.raw)
        if total > _max_upload_bytes():
            raise Refused(f"The documents come to more than {_max_upload_bytes() // (1024 * 1024)} MB; "
                          "send fewer, or attach them in the application and pass upload_session.")
        out.append((name, part.raw, role))
    return out


def _run_request(ask: Ask, account: dict, session: str):
    """The orchestrator's request, checked as app._rollout_request checks the
    page's -- the account comes from the token, never from the message."""
    from backend.agents.rollout.schemas import SUBJECTS, RunRequest
    from backend.rag import rag

    if ask.subject not in SUBJECTS:
        raise Refused(f"subject must be one of {sorted(SUBJECTS)}.")
    try:
        categories = [rag.check_category(c) for c in ask.categories]
    except ValueError as exc:
        raise Refused(str(exc)) from None
    fields = ask.model_dump(exclude={"document_role", "upload_session", "categories"})
    return RunRequest(**fields, categories=categories, upload_session=session,
                      user_id=account["id"])


def _strip_bytes(message: pb.Message) -> pb.Message:
    """The message as the task's history keeps it: file parts without their
    bytes. GetTask would otherwise send every document back on every poll."""
    kept = pb.Message()
    kept.CopyFrom(message)
    for part in kept.parts:
        if part.HasField("raw"):
            size = len(part.raw)
            part.ClearField("raw")
            part.text = f"[{part.filename or 'document'}: {size} bytes, received]"
    return kept


# --- the executor ---------------------------------------------------------------

# Artifacts, by the orchestrator event that carries them.
_ARTIFACTS = {"asis": "as-is-model", "gate": "quality-gates", "analysis": "analysis",
              "scores": "scores"}


class CopilotExecutor(AgentExecutor):
    def __init__(self) -> None:
        self._stops: dict[str, threading.Event] = {}
        self._active: dict[str, int] = {}
        self._lock = threading.Lock()

    # One calling app cannot start more than A2A_MAX_RUNS_PER_CALLER runs at
    # once: every run costs model tokens, and an agent in a loop would not
    # notice. Counted per OAuth client, so one looping app cannot use up the
    # slots of every other app that shares the service account.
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
        if context.current_task is None:
            task = new_task_from_user_message(message)
            del task.history[:]
            task.history.append(_strip_bytes(message))
            await event_queue.enqueue_event(task)
            task_id, context_id = task.id, task.context_id
        else:
            # Follow-ups are refused by CopilotRequestHandler before they get
            # here; this is the backstop. Leave the task as it is.
            return
        updater = TaskUpdater(event_queue, task_id, context_id)

        def say(text: str, data: dict | None = None) -> pb.Message:
            parts = [new_text_part(text)]
            if data is not None:
                parts.append(new_data_part(data, "application/json"))
            return updater.new_agent_message(parts)

        account = _account(context)
        if account is None:  # the middleware lets nobody through; belt and braces
            await updater.reject(say("Unauthorized."))
            return
        caller = _caller(context)
        if not self._claim(caller):
            await updater.reject(say(
                f"This caller already has {_max_runs_per_caller()} analyses running; "
                "wait for one to finish."))
            return
        stop = threading.Event()
        self._stops[task_id] = stop
        try:
            await self._run(message, account, updater, say, stop)
        except Refused as exc:
            await updater.reject(say(str(exc)))
        except asyncio.CancelledError:
            stop.set()
            raise
        finally:
            self._stops.pop(task_id, None)
            self._release(caller)

    async def _run(self, message: pb.Message, account: dict, updater: TaskUpdater,
                   say, stop: threading.Event) -> None:
        from backend.agents.rollout.schemas import SUBJECTS
        from backend.core import uploads

        ask = _read_ask(message)
        if ask.subject not in SUBJECTS:
            raise Refused(f"subject must be one of {sorted(SUBJECTS)}.")
        files = _files(message, ask.document_role or SUBJECTS[ask.subject].role)
        if not files and not ask.upload_session:
            raise Refused(f"Attach the {SUBJECTS[ask.subject].label} documentation as file "
                          "parts, or pass the upload_session that holds it.")
        session = ask.upload_session.strip()
        if session:
            try:
                ok = await asyncio.to_thread(
                    lambda: uploads.exists(session) and uploads.owner(session) == account["id"])
            except ValueError as exc:
                raise Refused(str(exc)) from None
            if not ok:
                # Someone else's is answered as a missing one, as the page does.
                raise Refused("This upload session has expired or does not exist.")

        await updater.start_work(say(
            f"Received {len(files)} document(s)" if files else "Using the attached documents"))

        if files:
            session = await self._upload(files, account, session, updater, say, stop)
            if session is None:
                return

        request = _run_request(ask, account, session)
        run_id: str | None = None
        async for event, data in self._follow(request, account, stop):
            if event == "scope":
                run_id = data.get("run_id")
                await updater.start_work(say(
                    f"Run {data.get('run_id')} started"
                    + (f" for {data['scope_label']}" if data.get("scope_label") else ""),
                    {"run_id": data.get("run_id"), "scope_label": data.get("scope_label", ""),
                     "subject": data.get("subject"), "model": data.get("model")}))
            elif event == "stage":
                await updater.start_work(say(
                    f"{data.get('stage')}: {data.get('status')}"
                    + (f" -- {data['detail']}" if data.get("detail") else "")))
            elif event in _ARTIFACTS:
                await updater.add_artifact([new_data_part(data, "application/json")],
                                           name=_ARTIFACTS[event], last_chunk=True)
            elif event == "done":
                await updater.complete(say(
                    f"Analysis complete. Review and decide on it in the application under "
                    f"Fit-Gap Copilot, run {data.get('run_id')}.", data))
                return
            elif event == "error":
                text = data.get("message") or "The analysis failed."
                if data.get("refused"):
                    await updater.reject(say(text, {"guardrail": data.get("guardrail")}))
                elif stop.is_set():
                    await updater.cancel(say("Stopped at the caller's request."))
                elif run_id is None:
                    # Before the run started: the orchestrator is saying what
                    # is wrong with the request (an unknown BPML code, no
                    # document of the subject's role), written for the person
                    # who sent it.
                    await updater.reject(say(text))
                else:
                    # During the run: an exception's text, which can name
                    # internals. It is kept with the run; the caller gets the
                    # run id to ask about.
                    log.warning("A2A run %s failed: %s", run_id, text)
                    await updater.failed(say(
                        f"The analysis failed (run {run_id}). The application's Fit-Gap "
                        "Copilot history has the details.", {"run_id": run_id}))
                return
        # The stream ended without `done` or `error`: the run thread died.
        await updater.failed(say("The analysis ended without a result."))

    async def _upload(self, files, account, session, updater, say, stop) -> str | None:
        """Convert, chunk and embed the documents into an upload session, as
        POST /api/uploads does, and say which file is being read."""
        from backend.core import uploads

        def new_session() -> str:
            try:
                uploads.sweep()
                return uploads.new_session(account["id"])
            finally:
                uploads.close()

        if not session:
            session = await asyncio.to_thread(new_session)
        for i, (name, raw, role) in enumerate(files, 1):
            if stop.is_set():
                await updater.cancel(say("Stopped at the caller's request."))
                return None
            await updater.start_work(say(f"Reading {name} ({i} of {len(files)}, {role})",
                                         {"upload_session": session}))

            def add(name=name, raw=raw, role=role) -> dict:
                folder = Path(tempfile.mkdtemp())
                try:
                    path = folder / name
                    path.write_bytes(raw)
                    return uploads.add_file(session, path, name, role)
                finally:
                    shutil.rmtree(folder, ignore_errors=True)
                    uploads.close()

            try:
                await asyncio.to_thread(add)
            except ValueError as exc:
                raise Refused(f"{name}: {exc}") from None
            except Exception:
                # The detail stays in the log: an exception's text can name
                # paths, hosts or libraries a caller has no business seeing.
                log.exception("A2A upload of %s into session %s failed", name, session)
                await updater.failed(say(f"{name} could not be read. Check that it opens, "
                                         "and try again."))
                return None
        return session

    async def _follow(self, request, account: dict, stop: threading.Event
                      ) -> AsyncIterator[tuple[str, Any]]:
        """Start the run on core/live.py, as the page does, and hand its
        events to the event loop as they arrive."""
        from backend.agents.rollout.orchestrator import run as ro_run
        from backend.auth import store as auth_store
        from backend.core import live as live_runs
        from backend.core import tracing

        def events():
            try:
                for event, data in ro_run(request, stop=stop):
                    if event == "scope" and isinstance(data, dict) and data.get("run_id"):
                        auth_store.log_event(account, "run", tool="rollout", run_id=data["run_id"],
                                             detail={"via": "a2a"})
                    yield event, data
            except SystemExit as exc:
                yield "error", {"message": str(exc)}

        def start():
            tracing.USER.set(account["username"])
            return live_runs.start("rollout", events(), account["id"], stop)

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

        threading.Thread(target=pump, daemon=True, name="rollout-a2a").start()
        while (item := await inbox.get()) is not None:
            yield item

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task
        task_id = context.task_id or (task.id if task else "")
        stop = self._stops.get(task_id)
        if stop is not None:
            # The pass in progress ends after its current model turn; the run
            # is recorded as failed, as the page's Stop button records it.
            stop.set()
        context_id = context.context_id or (task.context_id if task else "")
        updater = TaskUpdater(event_queue, task_id, context_id)
        await updater.cancel(updater.new_agent_message([new_text_part(
            "Stopped at the caller's request.")]))


# --- mounting -------------------------------------------------------------------

class CopilotRequestHandler(DefaultRequestHandler):
    """The SDK's handler, refusing a message that names an existing task.

    The Copilot has no input-required step for a follow-up to answer, and the
    SDK would otherwise queue the follow-up behind the task's run -- holding
    the caller's request open for minutes -- before the executor could say no.
    Refused here, the caller hears at once. The lookup is the owner's own, so
    another caller's task id is still "not found"."""

    def __init__(self, *, task_store: InMemoryTaskStore, **kwargs) -> None:
        super().__init__(task_store=task_store, **kwargs)
        self._tasks = task_store

    async def _refuse_follow_up(self, params, context) -> None:
        task_id = params.message.task_id
        if task_id and await self._tasks.get(task_id, context) is not None:
            raise UnsupportedOperationError(
                message="This task already has its run. Send a new message without a "
                        "taskId to start another analysis.")

    async def on_message_send(self, params, context):
        await self._refuse_follow_up(params, context)
        return await super().on_message_send(params, context)

    async def on_message_send_stream(self, params, context):
        await self._refuse_follow_up(params, context)
        async for event in super().on_message_send_stream(params, context):
            yield event


# Whether mount() put the routes on the app in this process. The settings
# can change while the app runs (Admin › Integrations), so the routes are
# added the first time they are needed and Gate answers 404 for them while
# the endpoint is switched off or incomplete.
MOUNTED = False
_mount_lock = threading.Lock()


def live() -> bool:
    """Switched on, with every setting the endpoint needs."""
    return enabled() and not problems()


def ensure(app) -> bool:
    """Mount the routes if the endpoint is live and they are not there yet."""
    if MOUNTED or not live():
        return MOUNTED and live()
    with _mount_lock:
        return MOUNTED or mount(app)


class Gate:
    """ASGI middleware in front of the card and the endpoint: 404 while the
    endpoint is off or incomplete, and the routes mounted on the first request
    after an Admin completes the settings -- in every worker process, since
    each one reads the same saved settings."""

    def __init__(self, inner, fastapi_app):
        self.inner = inner
        self.fastapi_app = fastapi_app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            if path == AGENT_CARD_WELL_KNOWN_PATH or path == A2A_PREFIX or path.startswith(A2A_PREFIX + "/"):
                if not await asyncio.to_thread(ensure, self.fastapi_app):
                    await send({"type": "http.response.start", "status": 404,
                                "headers": [(b"content-type", b"application/json")]})
                    await send({"type": "http.response.body", "body": b'{"detail":"Not Found"}'})
                    return
        await self.inner(scope, receive, send)


def install(app) -> None:
    """Called once by app.py: the gate, and the routes if already live."""
    app.add_middleware(Gate, fastapi_app=app)
    if enabled():
        ensure(app)
        if not MOUNTED:
            log.error("A2A is switched on but the A2A endpoint is NOT mounted: %s. "
                      "See docs/a2a.md or Admin › Integrations.", "; ".join(problems()))


async def _fresh_card(_copy: pb.AgentCard) -> pb.AgentCard:
    return build_card()


def mount(app) -> bool:
    """Add the card and the JSON-RPC endpoint to the FastAPI app. Called by
    app.py when A2A_ENABLED is set; otherwise neither route exists.

    Refuses -- logs why and mounts nothing -- when a setting the endpoint
    needs is missing: the rest of the application keeps running, and no card
    goes out pointing callers at an endpoint that cannot accept them."""
    wrong = problems()
    if wrong:
        log.error("A2A_ENABLED is set but the A2A endpoint is NOT mounted: %s. "
                  "See docs/a2a.md.", "; ".join(wrong))
        return False
    card = build_card()
    handler = CopilotRequestHandler(
        agent_executor=CopilotExecutor(),
        # In memory: a task outlives its connection but not a restart. The run
        # itself is in Postgres either way, under the id the task reports.
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    add_a2a_routes_to_fastapi(
        app,
        # Built again on every request, so a URL changed on the Admin page is
        # what callers read next; a short max-age for the same reason.
        agent_card_routes=create_agent_card_routes(card, card_modifier=_fresh_card,
                                                   cache_control="public, max-age=60"),
        jsonrpc_routes=create_jsonrpc_routes(
            handler, rpc_url=A2A_PREFIX, context_builder=AccountContextBuilder(),
            # Clients built on the 0.3 SDKs (message/send, message/stream)
            # still work; BTP and Copilot Studio samples are mostly 0.3.
            enable_v0_3_compat=True),
    )
    global MOUNTED
    MOUNTED = True
    return True


__all__ = ["build_card", "mount", "install", "ensure", "live", "Gate", "enabled", "problems", "CopilotExecutor",
           "CopilotRequestHandler", "Ask", "SKILL_ID"]
