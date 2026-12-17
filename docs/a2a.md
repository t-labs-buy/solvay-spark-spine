# Our agents over A2A: the Fit-Gap Copilot and the Evidence Agent

Another agent, such as an app on SAP BTP, can call two of this application's agents
without going through its pages or its session cookie. It reads an agent's **Agent
Card**, a public JSON file that describes the agent and how to call it, gets a token,
and sends one A2A message (A2A is the Agent2Agent protocol, a2a-protocol.org). It
follows the task until it ends and gets the results back as JSON.

- **The Fit-Gap Copilot** runs a Fit-to-Standard analysis: the message carries the
  parameters and the documents, and the As-Is model, quality gates, analysis and scores
  come back.
- **The Evidence Agent** answers one question from the corpus and the knowledge graph:
  claims, each with quoted evidence and a support score.

Each endpoint drives the same code as its page, so a run started over A2A gets the same
guardrails and the same history entry. Its owner is the service account.

| Route | Auth | What it does |
|---|---|---|
| `POST /a2a/token` | a connection key | OAuth 2.0 client credentials: trades a key's client ID and secret for a short-lived token |
| `GET /a2a/fitgap/.well-known/agent-card.json` | none | The Fit-Gap Copilot's card |
| `POST /a2a/fitgap` | token with scope `fitgap` | The Fit-Gap Copilot: JSON-RPC 2.0, A2A 1.0 (`SendMessage`, `SendStreamingMessage`, `GetTask`, `CancelTask`, `SubscribeToTask`, `ListTasks`). The 0.3 names (`message/send`, `message/stream`, `tasks/get`, `tasks/cancel`) also work |
| `GET /.well-known/agent-card.json`, `POST /a2a` | as above | The Copilot's first address, from when it was the only agent. Both still work for callers set up against them; this card points at `/a2a`. The two endpoints share one task store |
| `GET /a2a/evidence/.well-known/agent-card.json` | none | The Evidence Agent's card |
| `GET /.well-known/ai-catalog.json` | none | The list of the agents that are switched on, in the AI Catalog format (ai-catalog.io, 0.9, a draft), each pointing at its card. A system that knows only our domain finds the agents here; 404 while both are off |
| `POST /a2a/evidence` | token with scope `evidence` | The Evidence Agent, with the same methods |

Both cards list their endpoint for 1.0 and for 0.3, so clients of either version can read
them, and both name `/a2a/token` as their OAuth token URL.

The code: `backend/agents/a2a_server.py` (the gate, the token endpoint, mounting),
`backend/agents/rollout/a2a.py` and `backend/agents/evidence/a2a.py` (each agent's card
and executor), `backend/auth/oauth.py` (connection keys and tokens),
`backend/auth/bearer.py` (the token check) and `backend/auth/middleware.py` (the door:
body size, token, rate limit). `backend/tests/test_a2a.py` tests all of it. Run it with
`python backend/tests/test_a2a.py`.

## How a caller signs in

This application is its own small OAuth server. No XSUAA instance is involved.

1. An Admin makes a **connection key** on **Admin › Integrations** (*Edit* on the inbound
   panel, then *Connection keys*), names the calling app, and ticks the agents it may call.
   The page shows the client ID and the secret **once**. Only a scrypt hash of the secret is
   kept, as for passwords.
2. The caller asks for a token:

   ```http
   POST /a2a/token
   Authorization: Basic base64(<client_id>:<client_secret>)
   Content-Type: application/x-www-form-urlencoded

   grant_type=client_credentials
   ```

   The ID and secret may also go in the form body as `client_id` and `client_secret`. An
   optional `scope` (`fitgap`, `evidence`, or both, space-separated) asks for less than the
   key may do. The reply is `{"access_token", "token_type": "Bearer", "expires_in", "scope"}`.
   A token lasts `A2A_TOKEN_SECONDS` (default 3600).
3. The caller sends the token as `Authorization: Bearer <token>` to the agent's endpoint. A
   token whose scope lacks that agent is refused there.

Tokens are random strings, stored only as SHA-256 hashes, and checked by a lookup. So
switching a key off, giving it a new secret or deleting it ends its tokens on the next
request. Errors follow RFC 6749: `invalid_client` (401) for a wrong ID or secret or a
switched-off key, `unsupported_grant_type` and `invalid_scope` (400). After ten failed
attempts in a minute, a client ID is refused for the rest of that minute.

**On SAP BTP**, a Destination does all of this. Create one with these values:

| Field | Value |
|---|---|
| URL | the public URL, such as `https://solvay-sparkai.ivolve.cloud` |
| Proxy Type | `Internet` |
| Authentication | `OAuth2ClientCredentials` |
| Token Service URL | `<public URL>/a2a/token` |
| Client ID, Client Secret | from the connection key |

The calling app gets its token from the Destination service and never holds the secret
itself.

## Switching it on

The inbound panel's *Edit* form has three stops: the app on SAP BTP (the account calls run
as), the token URL, and our agents (the public URL and one switch per agent). Below them
are the connection keys. A value saved there wins over the matching `A2A_*` line in
`.env`, and a field left blank falls back to `.env` again
(`backend/integrations/inbound.py`). Saved settings apply to the next call, with no
restart: an agent's routes are added the first time they're needed, and a gate answers 404
for its card and endpoint while it is switched off or incomplete. Every save and every key
change is in the activity log (`a2a_inbound_updated`, `a2a_key_created`, `a2a_key_updated`,
`a2a_key_secret_renewed`, `a2a_key_deleted`).

If a required setting is missing, or the public URL isn't a bare https origin, the
endpoints stay closed and the panel lists what's missing. The rest of the application runs
as usual. `.env.example` lists every setting:

| Setting | Purpose |
|---|---|
| `A2A_ENABLED=1` | Switch the Fit-Gap Copilot on |
| `A2A_EVIDENCE_ENABLED=1` | Switch the Evidence Agent on |
| `A2A_PUBLIC_URL` | **Required.** The origin callers use, such as `https://solvay-sparkai.ivolve.cloud`, with no path. Plain http is allowed only for localhost |
| `A2A_SERVICE_ACCOUNT` | **Required.** The account every key's calls run as |
| `A2A_TOKEN_SECONDS` | How long a token lasts (default 3600) |
| `A2A_MAX_UPLOAD_MB` | Total document size per message (default 50). The request limit at the door is this as base64, plus 2 MB |
| `A2A_MAX_RUNS_PER_CALLER` | Runs one connection key may have in progress at once, per agent (default 2) |
| `A2A_MAX_REQUESTS_PER_MINUTE` | Requests per connection key per minute (default 120). Above it, the endpoint answers 429 with `Retry-After` |

Create the service account on the Admin page as an ordinary user, not an Admin. Then sign
in as it once and choose its own password: an account that's still on an Admin-chosen
password is held, and the endpoint refuses tokens for it until the password changes. Its
runs show up in its own history. Every key runs as this one account, but a task belongs to
the key that started it, so one calling app can't read or cancel another's tasks.

A refused token gets one sentence ("the token's identity is not allowed to call this
agent") for every problem with the account, so a valid token can't be used to find out
which accounts exist. The log has the precise reason. Problems with the token itself
(unknown, expired, not for this agent) are reported as such, because the caller can fix
them.

## One call to the Fit-Gap Copilot

```http
POST /a2a/fitgap
Authorization: Bearer <token from /a2a/token>
A2A-Version: 1.0
Content-Type: application/json

{ "jsonrpc": "2.0", "id": "1", "method": "SendStreamingMessage",
  "params": { "message": {
    "messageId": "6f1c…", "role": "ROLE_USER",
    "parts": [
      { "data": { "country": "Brazil", "scope_bpml": "4.0", "subject": "country_as_is" },
        "mediaType": "application/json" },
      { "text": "Where does Brazil deviate on credit checks?" },
      { "raw": "<base64>", "filename": "brazil-otc-asis.pdf", "mediaType": "application/pdf" },
      { "raw": "<base64>", "filename": "gt-otc.docx", "metadata": { "role": "template" } }
    ] } } }
```

- **The data part** carries the fields of the page's run form: `scope_bpml`, `subject`
  (`country_as_is` or `sap_best_practice`), `country`, `country_context`, `sap_release`,
  `gt_version`, `question`, `categories`, plus `upload_session` (documents already
  attached in the app, by the same account) and `document_role`. The endpoint rejects any
  field it doesn't recognise, so a typo can't slip through.
- **File parts** need a filename with its extension. Each file takes the role in its own
  `metadata.role`, otherwise `document_role`, otherwise the subject's own role (`as_is`).
  The endpoint refuses file parts given by URL, because fetching a caller's URL from
  inside this network isn't safe.
- **A text part** becomes the question if the data part doesn't set one.

**What comes back.** First the task, then status updates (`Reading brazil-otc-asis.pdf…`,
`Run ro_… started`, one per stage), then four JSON artifacts: `as-is-model`,
`quality-gates`, `analysis` and `scores`. The task ends in one of four states:

- `TASK_STATE_COMPLETED`: the final message carries the `run_id`, which also appears in
  the application's Fit-Gap Copilot history, where people review the findings and decide
  on them.
- `TASK_STATE_REJECTED`: the request itself was refused, for example by the scope
  guardrail, because there was no document, because a BPML code didn't resolve, or
  because a field was wrong. The message says what to fix.
- `TASK_STATE_FAILED`: the run broke. The message gives the `run_id` but not the
  exception's text, which can name internals; the details stay with the run in the
  application.
- `TASK_STATE_CANCELED`: the caller sent `CancelTask`. The pass in progress stops after
  its current model turn.

A run takes a few minutes. Either stream it (`SendStreamingMessage`, which sends an SSE
keep-alive every 15 s so proxies don't cut it), or send `SendMessage` with
`"configuration": {"returnImmediately": true}` and poll `GetTask`.

One message is one run. A message that names an existing `taskId` is refused at once
with a JSON-RPC error, because the Copilot never asks a follow-up question. To run again,
send a new message without a `taskId`.

**Refused at the door**, before the body is read: a request with no `Content-Length`
(411), a request larger than the limit (413), no valid token (401), and too many
requests (429).

## One call to the Evidence Agent

```http
POST /a2a/evidence
Authorization: Bearer <token from /a2a/token>
A2A-Version: 1.0
Content-Type: application/json

{ "jsonrpc": "2.0", "id": "1", "method": "SendMessage",
  "params": { "message": {
    "messageId": "7a2d…", "role": "ROLE_USER",
    "parts": [ { "text": "Which tickets are linked to process 4.5.1.3?" } ] } } }
```

The question is the text part, or `question` in a data part, which may also set
`categories` (restrict the corpus, as on the page; empty means all) and `memory` (let the
investigation use what earlier ones found). The endpoint rejects any other field.

**What comes back.** A status update as each engine is queried, then the JSON artifact
`answer` (`state`, `answer`, `claims` with their quoted evidence, `open_questions`,
`limits`) and, when it was scored, `evaluation`. The task ends `completed` with the
answer's text and the `run_id`, which also appears in the Evidence Agent's history. A
question it can't take (too short, a malformed category, an unknown field) ends
`rejected`; a run that breaks ends `failed`, with the run id but not the exception's text.
An investigation takes a minute or two: stream it, or send `"configuration":
{"returnImmediately": true}` and poll `GetTask`.

## Known limits

- **Tasks live in memory.** A restart forgets the A2A tasks, but not the runs, which
  stay in Postgres under the `run_id`. The app runs as one process, so this works. A
  second replica would need the SDK's database task store.
- **No push notifications.** The card says so, and callers stream or poll instead.
- **The card is public by design**, because discovery needs it. It names the skill and
  the endpoint, not any data.
- **The limits are per process**, like the task store: the run slots and the request
  window live in memory.
- **Deployment, not code:** the proxy in front of the app has to pass
  `/a2a` and everything under it, and `/.well-known/agent-card.json`, at the root of the host, with a read timeout
  longer than the 15 s keep-alive. It also has to allow bodies up to the limit above
  (nginx's `client_max_body_size`).

## Calling other agents

Everything above is about other agents calling the Copilot. The traffic also runs the
other way: the Copilot's agents can call agents that publish their own Agent Card, such
as a knowledge agent on SAP BTP. Each one is a **connection**, added on **Admin ›
Integrations** with the **New A2A connection** button. Each enabled connection becomes
one tool for the agents, named `a2a_<id>` (for example `a2a_knowledge_agent` or
`a2a_pricing_agent`). These tools sit beside `web_search` and follow the same rules: the
model decides what to ask, and the code decides whether the question goes out. The code
is in `backend/integrations/a2a_agents.py`. `backend/tests/test_a2a_agents.py` tests it
against a stand-in agent, and `backend/tests/test_integration_settings.py` tests the
Admin routes on a throwaway database.

**No connectors are needed on our side.** People often expect a Cloud Connector or a
Destination, but neither fits this direction. The Cloud Connector is a tunnel *from*
BTP *to* an on-premise system, and this call goes the other way, over the public
internet *into* BTP. A Destination is how an app *running on* BTP gets its tokens. This
app runs outside BTP, so it asks XSUAA (SAP's OAuth server on BTP) for a token itself.
In practice, the only thing an agent's owners have to create is a set of credentials.

**What to ask each agent's owners for:**

1. The Agent Card URL, usually `https://<host>/.well-known/agent-card.json`.
2. A **service key** with the OAuth2 client-credentials grant, on an XSUAA instance whose
   tokens the agent accepts: either the agent's own instance, or a separate caller
   instance that its `xs-security.json` grants the scope to (the mirror of the
   `grant-as-authority-to-apps` setup in "The BTP side" above). The key's `url`,
   `clientid` and `clientsecret` go into the form. The token URL is `<url>/oauth/token`.
3. The scope it checks, plus any rate or size limits.

**The Integrations tab** shows two things:

- **The Copilot's own A2A endpoint (inbound)**, read-only: whether it's live, its card
  URL, endpoint, scope, audience and service account. Those settings stay in `.env` and
  take effect at restart.
- **The agents the Copilot calls**, one row per connection, with its status (*Active*,
  *Incomplete* with what's missing, or *Off*), its tool name and its card's host. Each
  row can be tested, edited or deleted.

The form asks for a name (the id and the tool name are derived from it), a one-line
*what it knows* that the model reads to decide when to ask this agent, the card URL,
the token URL, the client ID and secret, and optional extras: a scope to request,
extra allowed hosts, calls per run (default 3), timeout (default 120 s) and the longest
answer kept (default 12,000 characters). A change takes effect on the agents' next tool
list, with no restart.

**The secret is write-only.** The page stores it encrypted in Postgres (table
`integration_settings`) and never sends it back, only whether one is set. The key for
that comes from `SETTINGS_SECRET_KEY`, or `AUTH_SECRET` if that isn't set. With neither
set, the page refuses to store a secret, because a random per-process key would lose it
at the next restart. If the key changes, the stored secret shows as unreadable and has
to be entered again.

**Test** fetches a fresh token and reads the card, and it can also send one question.
It reports each step, so a failure says whether XSUAA, the card or the agent refused.
Every add, change, test and delete goes to the activity log.

**The knowledge agent can also live in `.env`.** Before the Admin page existed, the one
knowledge agent was set with `KNOWLEDGE_AGENT_*` variables, and that still works: with
`KNOWLEDGE_AGENT_CARD_URL` set, a connection `knowledge_agent` appears in the list,
marked *set in .env*. Editing it on the page overrides the environment field by field,
and a field left blank keeps the `.env` value. It can't be deleted from the page while
`.env` defines it. The other connections exist only on the page.

| `.env` setting (knowledge agent only) | Form field |
|---|---|
| `KNOWLEDGE_AGENT_ENABLED=1` | Offer this agent |
| `KNOWLEDGE_AGENT_CARD_URL` | Agent Card URL |
| `KNOWLEDGE_AGENT_TOKEN_URL` | Token URL |
| `KNOWLEDGE_AGENT_CLIENT_ID`, `KNOWLEDGE_AGENT_CLIENT_SECRET` | Client ID, client secret |
| `KNOWLEDGE_AGENT_NAME`, `KNOWLEDGE_AGENT_DESCRIPTION` | Name, what it knows |
| `KNOWLEDGE_AGENT_SCOPE`, `KNOWLEDGE_AGENT_ALLOWED_HOSTS` | Scope, extra allowed hosts |
| `KNOWLEDGE_AGENT_MAX_CALLS`, `_TIMEOUT`, `_MAX_REPLY_CHARS` | The three limits |

**One call, step by step.** The client fetches a token and keeps it until a minute
before it expires. It reads the card and caches it for ten minutes. Then it sends one
A2A message: the question as a text part and, when the model gives one, a small data
part with the context (`country`, `bpml_code`). If the task comes back unfinished, the
client polls `GetTask` until the task ends or the timeout runs out. Each connection has
its own token, card cache and budget per run.

**What the code refuses.** A card is data that someone else controls. So the endpoint
it names must use https and sit on the card's own host or on one of the connection's
extra allowed hosts, because otherwise a changed card could send our token anywhere.
The token goes only to that endpoint, never to the card URL. A question that holds
contact details doesn't go out. Neither does one in a holdout run, nor one past the
connection's budget for the run.

**What comes back is external.** An answer is handled like a web page. Contact details
are masked, the length is capped, and the text is stored in the run's retrieval record
under an `A2A:` chunk id. The verifier then checks any quote taken from it word for
word, the investigation log files the call under the `a2a` engine, and the Evidence
Agent's scoring keeps a claim that rests only on external sources below one that rests
on the programme's own documents. A task that ends failed or rejected comes back as a
short error, and the agent carries on without it.

**Smoke test** for one connection, outside any agent run:

```bash
python -m backend.integrations.a2a_agents knowledge_agent "What is the credit-check process in Brazil?"
```

**Not done yet.** The tools are offered to the agents. No orchestrator stage calls one
on every run. If an agent turns out to answer something every run needs, a fixed call
in `backend/agents/rollout/orchestrator.py` would be the next step.
