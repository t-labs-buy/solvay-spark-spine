# The Fit-Gap Copilot over A2A

Another agent, such as an app on SAP BTP, can now run a Fit-to-Standard analysis without
going through this application's pages or its session cookie. It reads the Copilot's
**Agent Card**, a public JSON file that describes the agent and how to call it, and then
sends one A2A message (A2A is the Agent2Agent protocol, a2a-protocol.org) that carries
the parameters and the documents. It follows the task until it ends, and gets the
As-Is model, the quality gates, the analysis and the scores back as JSON.

The A2A endpoint drives the same `orchestrator.run()` that the page drives, so a run
started over A2A gets the same guardrails, the same quality gates and the same history
entry. Its owner is the account the caller's token maps to.

| Route | Auth | What it does |
|---|---|---|
| `GET /.well-known/agent-card.json` | none | The card: name, skill, endpoint, security scheme. It lists the endpoint for 1.0 and for 0.3, so clients of either version can read it |
| `POST /a2a` | XSUAA bearer token | JSON-RPC 2.0, A2A 1.0 (`SendMessage`, `SendStreamingMessage`, `GetTask`, `CancelTask`, `SubscribeToTask`, `ListTasks`). The 0.3 names (`message/send`, `message/stream`, `tasks/get`, `tasks/cancel`) also work |

The code is in `backend/agents/rollout/a2a.py` (the card, the executor and the request
handler), `backend/auth/bearer.py` (the token check) and `backend/auth/middleware.py`
(the door: body size, token, rate limit). `backend/tests/test_a2a.py` tests both. Run
it with `python backend/tests/test_a2a.py`.

## Switching it on

There are two places to set this up, and they can be mixed. **Admin › Integrations**
has an *Edit* button on the inbound panel: a form with the same three stops as the
panel (the app on SAP BTP, XSUAA sign-in, the Copilot). The sign-in asks only for what
the BTP team sends: the **XSUAA URL** (the service key's `url`), the **xsappname** and
the **scope name**. From them the form works out `A2A_JWKS_URL` (`<url>/token_keys`),
`A2A_ISSUER` and `A2A_TOKEN_URL` (`<url>/oauth/token`), `A2A_AUDIENCE` (the xsappname)
and `A2A_REQUIRED_SCOPE` (`<xsappname>.<scope name>`). *Paste the service key instead*
fills the first two from the key's JSON. A value saved there wins over the matching `A2A_*` line in
`.env`, and a field left blank falls back to `.env` again
(`backend/integrations/inbound.py`). Saved settings apply to the next call, with no
restart: the routes are added the first time they're needed, and a gate answers 404
for the card and `/a2a` while the endpoint is switched off or incomplete. Every save is
in the activity log as `a2a_inbound_updated`. Nothing here is secret, so nothing is
encrypted: the Copilot checks tokens against XSUAA's public keys.

Switching it on isn't enough on its own. If a required setting below is missing, or the
public URL isn't a bare https origin, the endpoint stays closed and the panel lists what
is missing (at startup the log says the same: `A2A is switched on but the A2A endpoint is
NOT mounted: …`). The rest of the application runs as usual, and no card goes out
pointing callers at something they can't use. `.env.example` lists every setting:

| Setting | Purpose |
|---|---|
| `A2A_ENABLED=1` | Mount the two routes |
| `A2A_PUBLIC_URL` | **Required.** The origin callers use, such as `https://solvay-sparkai.ivolve.cloud`, with no path. The card advertises `<this>/a2a`. Plain http is allowed only for localhost |
| `A2A_JWKS_URL` | **Required.** XSUAA's signing keys, `https://<subdomain>.authentication.<region>.hana.ondemand.com/token_keys`, over https. This is the only place keys come from: the code never follows the `jku` header in a token. The keys are cached for 10 minutes, and a token naming an unknown key triggers at most one refresh a minute |
| `A2A_ISSUER` | **Required.** The expected `iss`, which pins the XSUAA tenant. Copy it from a decoded token, usually `…/oauth/token` |
| `A2A_AUDIENCE` | **Required.** This app's xsappname as it appears in `aud`, such as `spark-spine!t42` |
| `A2A_REQUIRED_SCOPE` | **Required.** The **full** scope, such as `spark-spine!t42.fitgap.run`. The match is exact, so another app's `….fitgap.run` doesn't pass |
| `A2A_TOKEN_URL` | Shown on the card, so callers know where to get a token |
| `A2A_SERVICE_ACCOUNT` | The account that client-credentials tokens map to. If it's unset, those tokens are refused |
| `A2A_ALLOWED_USERS` | The people whose tokens may act as themselves, written as `origin:user_name=local_username` and comma-separated, for example `sap.custom:maria.silva@solvay.com=maria`. See below |
| `A2A_USER_CLAIM` | The claim that names a person (default `user_name`) |
| `A2A_MAX_UPLOAD_MB` | Total document size per message (default 50). The request limit at the door is this as base64, plus 2 MB |
| `A2A_MAX_RUNS_PER_CALLER` | Runs one calling app (one OAuth client) may have in progress at once (default 2) |
| `A2A_MAX_REQUESTS_PER_MINUTE` | Requests per calling app per minute (default 120). Above it, the endpoint answers 429 with `Retry-After` |

Create the service account on the Admin page as an ordinary user, not an Admin. Then sign
in as it once and choose its own password: an account that's still on an Admin-chosen
password is held, and the endpoint refuses tokens for it until the password changes. Its
runs show up in its own history.

### Which account a token becomes

A token never becomes an account because a name happens to match.

- **A client-credentials token** (one that names no person) becomes `A2A_SERVICE_ACCOUNT`.
- **A token that names a person** (from `OAuth2UserTokenExchange`) becomes an account only
  if `A2A_ALLOWED_USERS` lists that person, under their identity provider (the token's
  `origin` claim, such as `sap.custom` for IAS) and their user name. The user name is
  matched with case ignored. Anyone not listed is refused, even when a local account has
  the same name. An identity-provider user called `root` never becomes the local Admin
  `root`.
- **An Admin account is always refused**, whether a person's token or the service account
  maps to it. An Admin can see everyone's runs, which is more than any caller needs.

A refused token gets one sentence ("the token's identity is not allowed to call this
agent") whatever the reason, so a valid token can't be used to find out which accounts
exist. The log has the precise reason. Problems with the token itself (expired, wrong
scope, wrong issuer) are reported as such, because the caller can fix them.

## The BTP side

**XSUAA.** The Copilot's own XSUAA instance defines the scope and grants it to the
caller. In `xs-security.json`:

```json
{
  "xsappname": "spark-spine",
  "tenant-mode": "dedicated",
  "scopes": [{
    "name": "$XSAPPNAME.fitgap.run",
    "description": "Start and follow Fit-Gap Copilot analyses",
    "grant-as-authority-to-apps": ["$XSSERVICENAME(<caller-xsuaa-instance>)"]
  }],
  "role-templates": [{
    "name": "FitGapCaller",
    "scope-references": ["$XSAPPNAME.fitgap.run"]
  }]
}
```

The calling app accepts the grant with `"authorities": ["$XSAPPNAME(application,spark-spine).fitgap.run"]`
in its own `xs-security.json`. Use that for client credentials. When runs should belong to
the signed-in person, use `foreign-scope-references` and a role collection instead.
Check this syntax against the current SAP documentation before you rely on it.

**Destination.** In the BTP cockpit, create a destination named `FITGAP_COPILOT` with the
URL `A2A_PUBLIC_URL` and the authentication `OAuth2ClientCredentials` (or
`OAuth2UserTokenExchange`), using the token URL, client ID and secret from the caller's
XSUAA binding. The calling app gets its token from the Destination service and never
holds the secret itself.

## One call

```http
POST /a2a
Authorization: Bearer <XSUAA token>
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
  `/.well-known/agent-card.json` and `/a2a` at the root of the host, with a read timeout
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
