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

Both routes stay off until `A2A_ENABLED` is set. Setting it isn't enough on its own,
though. If a required setting below is missing, or `A2A_PUBLIC_URL` isn't a bare https
origin, the app mounts nothing and logs the reason at startup (`A2A_ENABLED is set but
the A2A endpoint is NOT mounted: …`). The rest of the application runs as usual, and no
card goes out pointing callers at something they can't use. `.env.example` lists every
setting:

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
