/** The form behind "New A2A connection" and "Edit" on Admin › Integrations.
 *
 *  Laid out as the connection itself: the three places every call passes
 *  through, left to right on one line (ConnectionPath.tsx), and under each
 *  the fields that belong to it -- the Copilot's side (name, what it knows,
 *  limits), the XSUAA sign-in (token URL, client ID, secret) and the agent on
 *  SAP BTP (its Agent Card). An icon stays faint until its fields are
 *  complete, then takes on full ink with a small tick.
 *
 *  "Paste service key" fills the token URL, client ID and secret from the JSON
 *  of a BTP service key. The pasted text stays in the browser until Save. */
import {
  Alert, Box, Button, CircularProgress, Collapse, Dialog, IconButton, InputAdornment, Stack, Switch, TextField,
  Typography,
} from "@mui/material";
import { type Theme, useTheme } from "@mui/material/styles";
import { BotMessageSquare, Eye, EyeOff, KeyRound, LibraryBig, X } from "lucide-react";
import { useState } from "react";

import { admin, type A2AConnection, type A2AConnectionSave, type A2AField, type Integrations } from "../../api";
import { MONO } from "../quality/parts";
import { inks, Path, Place } from "./ConnectionPath";

type Text = "name" | "description" | "card_url" | "token_url" | "client_id" | "scope" | "allowed_hosts";
type Num = "max_calls" | "timeout" | "max_reply_chars";
export type Form = Record<Text, string> & Record<Num, string> & {
  id: string; enabled: boolean; secret: string; clearSecret: boolean;
};

export const EMPTY: Form = {
  id: "", name: "", description: "", card_url: "", token_url: "", client_id: "", scope: "", allowed_hosts: "",
  max_calls: "", timeout: "", max_reply_chars: "", enabled: true, secret: "", clearSecret: false,
};

export function toForm(c: A2AConnection): Form {
  const saved = (k: A2AField) => (c.fields[k].source === "admin" ? String(c.fields[k].value ?? "") : "");
  return {
    id: c.id, name: saved("name"), description: saved("description"), card_url: saved("card_url"),
    token_url: saved("token_url"), client_id: saved("client_id"), scope: saved("scope"),
    allowed_hosts: saved("allowed_hosts"), max_calls: saved("max_calls"), timeout: saved("timeout"),
    max_reply_chars: saved("max_reply_chars"), enabled: c.switched_on, secret: "", clearSecret: false,
  };
}

const WELL_KNOWN = "/.well-known/agent-card.json";
const LOCAL = new Set(["localhost", "127.0.0.1", "[::1]"]);

/** "ok", "empty" or what is wrong with a URL the server will only accept over https. */
export function checkUrl(v: string): "ok" | "empty" | string {
  if (!v.trim()) return "empty";
  try {
    const u = new URL(v.trim());
    if (u.protocol === "https:" || (u.protocol === "http:" && LOCAL.has(u.hostname))) return "ok";
    return "Must start with https://";
  } catch {
    return "Not a full URL. It should start with https://";
  }
}

/** The same id the server derives from a name (a2a_agents.slug). */
function slug(name: string): string {
  let s = name.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  if (s && !/^[a-z]/.test(s)) s = `agent_${s}`;
  return s.slice(0, 40);
}

/** url, clientid, clientsecret and xsappname from a BTP service key, wherever the JSON nests them. */
export function readServiceKey(text: string): { url: string; clientid: string; clientsecret: string; xsappname: string } | string {
  let raw: unknown;
  try { raw = JSON.parse(text); } catch { return "That isn't valid JSON. Copy the whole service key, braces included."; }
  const look = (o: unknown): Record<string, unknown> | null => {
    if (!o || typeof o !== "object") return null;
    const r = o as Record<string, unknown>;
    if (typeof r.clientid === "string" && typeof r.url === "string") return r;
    for (const k of ["uaa", "credentials", "xsuaa"]) {
      const inner = look(r[k]);
      if (inner) return inner;
    }
    return null;
  };
  const k = look(raw);
  if (!k) return "No url and clientid found. Use the service key of the agent's XSUAA instance.";
  return { url: String(k.url), clientid: String(k.clientid), clientsecret: String(k.clientsecret ?? ""),
           xsappname: String(k.xsappname ?? "") };
}

// --- small parts ---------------------------------------------------------------

export const plain = { inputLabel: { shrink: true } } as const;
export const code = { inputLabel: { shrink: true }, htmlInput: { style: { fontFamily: MONO, fontSize: 14.5 }, spellCheck: false } } as const;
/** Crimson pink for the names of required fields: deep on white, lighter on dark. */
const REQUIRED_LIGHT = "#c2185b";
const REQUIRED_DARK = "#f48fb1";

export const fieldSx = {
  // MUI scales a label to 75% once it sits above the field; keep it at full size instead.
  "& .MuiInputLabel-root": { fontSize: 14, fontWeight: 600, color: "text.primary" },
  "& .MuiInputLabel-root.MuiInputLabel-shrink": { transform: "translate(0, -4px) scale(1)" },
  "& .MuiInputLabel-root.Mui-focused": { color: "primary.main" },
  // A field that must be filled in: its name in crimson pink, focused or not.
  "& .MuiInputLabel-root.Mui-required, & .MuiInputLabel-root.Mui-required.Mui-focused": {
    color: (t: Theme) => (t.palette.mode === "dark" ? REQUIRED_DARK : REQUIRED_LIGHT) },
  "& .MuiInputLabel-root.Mui-error, & .MuiInputLabel-root.Mui-required.Mui-error": { color: "error.main" },
  "& .MuiInput-root": { mt: 2.75, fontSize: 16 },
  "& .MuiFormHelperText-root": { fontSize: 13.5, lineHeight: 1.45, color: "text.secondary", mt: 0.75 },
  "& .MuiFormHelperText-root.Mui-error": { color: "error.main" },
  // A placeholder is an example, not a value: lighter than anything typed.
  "& .MuiInputBase-input::placeholder, & .MuiInputBase-inputMultiline::placeholder": {
    color: "text.secondary", opacity: 0.45, fontStyle: "normal" },
  // Fainter still in the field being typed in, so the cursor stands out.
  "& .MuiInputBase-root.Mui-focused .MuiInputBase-input::placeholder": { opacity: 0.25 },
};

// --- the dialog ----------------------------------------------------------------

export default function ConnectionDialog({ connection, canStoreSecret, defaults, takenIds, onClose, onSaved }: {
  connection: A2AConnection | null;
  canStoreSecret: boolean;
  defaults: Integrations["defaults"];
  takenIds: string[];
  onClose: () => void;
  onSaved: (c: A2AConnection, created: boolean) => void;
}) {
  const theme = useTheme();
  const c = inks(theme.palette.mode === "dark");
  const creating = connection === null;
  const [form, setForm] = useState<Form>(connection ? toForm(connection) : EMPTY);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showSecret, setShowSecret] = useState(false);
  const [limitsOpen, setLimitsOpen] = useState(false);
  const [pasteOpen, setPasteOpen] = useState(false);
  const [pasted, setPasted] = useState("");
  const [pasteError, setPasteError] = useState<string | null>(null);
  const [touched, setTouched] = useState<Record<string, boolean>>({});
  const set = <K extends keyof Form>(k: K, v: Form[K]) => setForm((f) => ({ ...f, [k]: v }));
  const touch = (k: string) => setTouched((t) => ({ ...t, [k]: true }));

  const fromEnv = (k: A2AField) => connection?.fields[k]?.source === "env";
  const envValue = (k: A2AField) => (fromEnv(k) ? String(connection?.fields[k].value ?? "") : "");
  const effective = (k: Text) => form[k].trim() || envValue(k);

  const id = creating ? slug(form.name) : connection.id;
  const tool = id ? `a2a_${id}` : "";
  const cardUrl = effective("card_url");
  const tokenUrl = effective("token_url");
  const cardCheck = checkUrl(cardUrl);
  const tokenCheck = checkUrl(tokenUrl);
  const resolvedCard = cardCheck === "ok"
    ? (new URL(cardUrl).pathname.replace(/\/$/, "") ? cardUrl : `${cardUrl.replace(/\/$/, "")}${WELL_KNOWN}`)
    : "";
  const secretReady = !form.clearSecret && (!!form.secret.trim() || !!connection?.secret.set);
  const idTaken = creating && !!id && takenIds.includes(id);

  const nameOk = !!(form.name.trim() || envValue("name") || !creating) && !idTaken;
  const gateOk = tokenCheck === "ok" && !!effective("client_id") && secretReady;
  const agentOk = cardCheck === "ok";
  const ready = nameOk && gateOk && agentOk;
  // The first thing still missing, in the order the call travels.
  const next = !nameOk ? (idTaken ? "Choose a name no other connection uses." : "Give the agent a name.")
    : tokenCheck !== "ok" ? "Add the token URL."
    : !effective("client_id") ? "Add the client ID."
    : !secretReady ? "Add the client secret."
    : !agentOk ? "Add the Agent Card URL." : "";

  const placeholder = (k: A2AField, fallback = "") => {
    if (fromEnv(k)) return `From .env: ${envValue(k)}`;
    const d = defaults[k];
    return d !== undefined && d !== "" && typeof d !== "boolean" ? `${d} (default)` : fallback;
  };
  const urlError = (k: "card_url" | "token_url", check: string) =>
    touched[k] && check !== "ok" && check !== "empty" ? check : "";

  const applyKey = () => {
    const key = readServiceKey(pasted);
    if (typeof key === "string") { setPasteError(key); return; }
    const base = key.url.replace(/\/+$/, "");
    setForm((f) => ({
      ...f,
      token_url: base.endsWith("/oauth/token") ? base : `${base}/oauth/token`,
      client_id: key.clientid,
      secret: key.clientsecret || f.secret,
      clearSecret: false,
    }));
    setPasted(""); setPasteError(null); setPasteOpen(false);
  };

  const save = async () => {
    const body: A2AConnectionSave = {
      name: form.name.trim(), description: form.description.trim(), enabled: form.enabled,
      card_url: form.card_url.trim(), token_url: form.token_url.trim(), client_id: form.client_id.trim(),
      scope: form.scope.trim(), allowed_hosts: form.allowed_hosts.trim(),
    };
    if (creating) body.id = id;
    for (const k of ["max_calls", "timeout", "max_reply_chars"] as Num[]) body[k] = form[k].trim() ? Number(form[k]) : null;
    if (form.clearSecret) body.clear_secret = true;
    else if (form.secret.trim()) body.client_secret = form.secret.trim();
    setSaving(true);
    try {
      const saved = creating ? await admin.createA2A(body) : await admin.updateA2A(connection.id, body);
      onSaved(saved, creating);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const agentLabel = form.name.trim() || (creating ? "The agent on SAP BTP" : connection.name);
  const quietLink = {
    all: "unset", cursor: "pointer", fontSize: 14.5, color: "primary.main", textDecoration: "underline",
    textDecorationColor: c.ground, textUnderlineOffset: "3px",
    "&:hover": { color: "text.primary" },
    "&:focus-visible": { outline: `2px solid ${theme.palette.primary.main}`, outlineOffset: 2, borderRadius: "2px" },
  } as const;

  return (
    <Dialog open onClose={onClose} maxWidth="lg" fullWidth
            slotProps={{ paper: { sx: { borderRadius: "14px", bgcolor: "background.paper", backgroundImage: "none" } } }}>
      <Stack direction="row" sx={{ alignItems: "flex-start", px: { xs: 3, md: 5 }, pt: 3.5 }}>
        <Box sx={{ flex: 1 }}>
          <Typography sx={{ fontSize: 24, fontWeight: 600, letterSpacing: "-0.01em" }}>
            {creating ? "New A2A connection" : connection.name}
          </Typography>
          <Typography sx={{ fontSize: 15.5, color: c.label, mt: 0.75, maxWidth: 680 }}>
            {creating
              ? "Every question the Copilot asks another agent passes through three places. Fill in each one."
              : connection.env_only ? "Set in the server's .env. A field left blank keeps the .env value."
              : "Changes take effect on the agents' next tool list."}
          </Typography>
        </Box>
        <IconButton onClick={onClose} aria-label="Close" sx={{ color: c.label, mt: -0.5 }}><X size={18} /></IconButton>
      </Stack>

      <Box sx={{ px: { xs: 3, md: 5 }, pt: 4, pb: 3, overflowY: "auto" }}>
        {error && <Alert severity="error" sx={{ mb: 2 }} onClose={() => setError(null)}>{error}</Alert>}
        {!creating && connection.switched_on && connection.problems.length > 0 && (
          <Alert severity="warning" sx={{ mb: 2 }}>Not offered to the agents yet: {connection.problems.join("; ")}.</Alert>
        )}
        <Path c={c}>
          {/* the Copilot's side */}
          <Box>
            <Place icon={BotMessageSquare} done={nameOk} next c={c}>Fit-Gap Copilot</Place>
            <Stack spacing={2.5} sx={fieldSx}>
              <TextField variant="standard" label="Name of the agent" required={creating} value={form.name}
                         autoFocus={creating} placeholder={placeholder("name", "Knowledge agent")} slotProps={plain}
                         error={idTaken}
                         helperText={idTaken ? `${id} is already taken.` : tool ? `The agents call it as ${tool}` : " "}
                         onChange={(e) => set("name", e.target.value)} />
              <TextField variant="standard" label="What it knows" value={form.description} multiline maxRows={4}
                         placeholder={placeholder("description", "SAP processes and programme decisions")}
                         helperText="The model reads this to decide when to ask it." slotProps={plain}
                         onChange={(e) => set("description", e.target.value)} />
              <Box>
                <Box component="button" type="button" sx={quietLink} aria-expanded={limitsOpen}
                     onClick={() => setLimitsOpen((o) => !o)}>
                  {form.max_calls || defaults.max_calls} questions per run, {form.timeout || defaults.timeout} s to answer
                </Box>
                <Collapse in={limitsOpen}>
                  <Stack spacing={2} sx={{ mt: 2 }}>
                    <TextField variant="standard" type="number" label="Questions per run" value={form.max_calls}
                               placeholder={placeholder("max_calls")} helperText="1 to 20" slotProps={plain}
                               onChange={(e) => set("max_calls", e.target.value)} />
                    <TextField variant="standard" type="number" label="Seconds to answer" value={form.timeout}
                               placeholder={placeholder("timeout")} helperText="5 to 600" slotProps={plain}
                               onChange={(e) => set("timeout", e.target.value)} />
                    <TextField variant="standard" type="number" label="Longest answer kept" value={form.max_reply_chars}
                               placeholder={placeholder("max_reply_chars")} helperText="In characters" slotProps={plain}
                               onChange={(e) => set("max_reply_chars", e.target.value)} />
                  </Stack>
                </Collapse>
              </Box>
            </Stack>
          </Box>

          {/* the XSUAA sign-in */}
          <Box>
            <Place icon={KeyRound} done={gateOk} next c={c}>XSUAA sign-in</Place>
            <Stack spacing={2.5} sx={fieldSx}>
              <Box>
                <Box component="button" type="button" sx={quietLink} onClick={() => { setPasteOpen((o) => !o); setPasteError(null); }}>
                  {pasteOpen ? "Type the values instead" : "Paste the service key instead"}
                </Box>
                <Collapse in={pasteOpen} unmountOnExit>
                  <TextField multiline minRows={5} fullWidth variant="outlined" size="small" sx={{ mt: 1.5 }}
                             value={pasted} onChange={(e) => setPasted(e.target.value)}
                             placeholder={'{\n  "url": "https://…authentication…hana.ondemand.com",\n  "clientid": "sb-…",\n  "clientsecret": "…"\n}'}
                             error={!!pasteError}
                             helperText={pasteError || "Read in this browser only. Nothing is saved until you add the connection."}
                             slotProps={{ htmlInput: { style: { fontFamily: MONO, fontSize: 13.5 }, spellCheck: false } }} />
                  <Button size="small" variant="outlined" color="inherit" disabled={!pasted.trim()} onClick={applyKey}
                          sx={{ mt: 1, borderColor: c.ground }}>Fill in the sign-in</Button>
                </Collapse>
              </Box>
              <TextField variant="standard" label="Token URL" required={!fromEnv("token_url")} value={form.token_url}
                         placeholder={placeholder("token_url", "https://…/oauth/token")} slotProps={code}
                         onBlur={() => touch("token_url")} error={!!urlError("token_url", tokenCheck)}
                         helperText={urlError("token_url", tokenCheck) || "The service key's url, then /oauth/token"}
                         onChange={(e) => set("token_url", e.target.value)} />
              <TextField variant="standard" label="Client ID" required={!fromEnv("client_id")} value={form.client_id}
                         placeholder={placeholder("client_id", "sb-…")} slotProps={code}
                         onChange={(e) => set("client_id", e.target.value)} />
              <TextField variant="standard" label="Client secret" required={creating} autoComplete="new-password"
                         type={showSecret ? "text" : "password"} value={form.secret}
                         disabled={form.clearSecret || !canStoreSecret}
                         placeholder={connection?.secret.set
                           ? (connection.secret.source === "admin" ? "Stored. Type to replace" : "From .env. Type to override")
                           : ""}
                         helperText={!canStoreSecret ? "Set SETTINGS_SECRET_KEY on the server first."
                           : "Kept encrypted. It isn't shown again."}
                         slotProps={{
                           ...code,
                           input: {
                             endAdornment: (
                               <InputAdornment position="end">
                                 <IconButton size="small" aria-label={showSecret ? "Hide the secret" : "Show the secret"}
                                             onClick={() => setShowSecret((v) => !v)} sx={{ color: c.label }}>
                                   {showSecret ? <EyeOff size={15} /> : <Eye size={15} />}
                                 </IconButton>
                               </InputAdornment>
                             ),
                           },
                         }}
                         onChange={(e) => set("secret", e.target.value)} />
              {connection?.secret.source === "admin" && connection.secret.set && (
                <Stack direction="row" sx={{ alignItems: "center", ml: -1 }}>
                  <Switch size="small" checked={form.clearSecret} onChange={(e) => set("clearSecret", e.target.checked)} />
                  <Typography sx={{ fontSize: 14.5, color: c.label }}>Remove the stored secret</Typography>
                </Stack>
              )}
              <TextField variant="standard" label="Scope to ask for" value={form.scope}
                         placeholder={placeholder("scope", "Usually left empty")} slotProps={code}
                         onChange={(e) => set("scope", e.target.value)} />
            </Stack>
          </Box>

          {/* the agent on SAP BTP */}
          <Box>
            <Place icon={LibraryBig} done={agentOk} c={c}>{agentLabel}</Place>
            <Stack spacing={2.5} sx={fieldSx}>
              <TextField variant="standard" label="Agent Card URL" required={!fromEnv("card_url")} value={form.card_url}
                         placeholder={placeholder("card_url", "https://…/.well-known/agent-card.json")} slotProps={code}
                         onBlur={() => touch("card_url")} error={!!urlError("card_url", cardCheck)}
                         helperText={urlError("card_url", cardCheck)
                           || (resolvedCard && resolvedCard !== cardUrl ? `Reads ${resolvedCard}` : "Its public description, with the endpoint to call")}
                         onChange={(e) => set("card_url", e.target.value)} />
              <TextField variant="standard" label="Other hosts it may answer from" value={form.allowed_hosts}
                         placeholder={placeholder("allowed_hosts", "Usually left empty")} slotProps={code}
                         helperText="Only if the card names an endpoint on another host"
                         onChange={(e) => set("allowed_hosts", e.target.value)} />
              <Typography sx={{ fontSize: 14, color: c.label, lineHeight: 1.55 }}>
                No Cloud Connector or Destination is needed. The Copilot calls into BTP over https with its own token.
              </Typography>
            </Stack>
          </Box>
        </Path>
      </Box>

      <Stack direction="row" spacing={2} sx={{ alignItems: "center", px: { xs: 3, md: 5 }, py: 2,
                                               borderTop: `1px solid ${c.ground}` }}>
        <Stack direction="row" sx={{ alignItems: "center", ml: -1 }}>
          <Switch checked={form.enabled} onChange={(e) => set("enabled", e.target.checked)}
                  slotProps={{ input: { "aria-label": "Offer this agent to the Copilot's agents" } }} />
          <Typography sx={{ fontSize: 15 }}>{form.enabled ? "Offered to the agents" : "Kept, but switched off"}</Typography>
        </Stack>
        <Box sx={{ flex: 1 }} />
        {next && <Typography sx={{ fontSize: 14.5, color: c.label, display: { xs: "none", sm: "block" } }}>{next}</Typography>}
        <Button onClick={onClose} color="inherit" sx={{ color: "text.primary", fontSize: 15 }}>Cancel</Button>
        <Button variant="contained" disableElevation onClick={save}
                disabled={saving || (creating && !ready) || idTaken}
                startIcon={saving ? <CircularProgress size={14} color="inherit" /> : undefined}
                sx={{ px: 2.75, fontSize: 15, bgcolor: "text.primary", color: "background.paper",
                      "&:hover": { bgcolor: "text.primary", opacity: 0.88 } }}>
          {creating ? "Add connection" : "Save changes"}
        </Button>
      </Stack>
    </Dialog>
  );
}
