/** "Edit" on the inbound panel of Admin › Integrations: the settings of the
 *  application's own A2A agents -- the Fit-Gap Copilot and the Evidence
 *  Agent -- which other agents (an app on SAP BTP) call.
 *
 *  The same three-stop path as the connection form (ConnectionPath.tsx), in
 *  the direction this call travels: the app on SAP BTP, the token it gets from
 *  this application's own token endpoint, then the agents. Under the path go
 *  the connection keys: the client ID and secret each calling app signs in
 *  with (backend/auth/oauth.py). No XSUAA is involved.
 *
 *  The settings above apply when saved; a key is made, switched, renewed or
 *  deleted at once, because its secret has to be shown the moment it exists.
 *  A field left blank keeps the A2A_* value from .env, shown as its
 *  placeholder. Saved settings apply on the next request, with no restart. */
import {
  Alert, Box, Button, Checkbox, Chip, CircularProgress, Dialog, FormControlLabel, IconButton, Stack, Switch,
  TextField, Tooltip, Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { BotMessageSquare, CheckCircle2, Cloud, Copy, KeyRound, Plus, RefreshCw, Trash2, X } from "lucide-react";
import { useState } from "react";

import { admin, type A2AInbound, type A2AKey, type InboundAgent, type InboundSave } from "../../api";
import { MONO } from "../quality/parts";
import { checkUrl, code, fieldSx } from "./ConnectionDialog";
import { inks, Path, Place } from "./ConnectionPath";

const AGENTS: InboundAgent[] = ["fitgap", "evidence"];

/** The address this page is open on, which is where callers reach the agents. */
const pageOrigin = () => (typeof window === "undefined" ? "" : window.location.origin);

function bareOrigin(v: string): "ok" | "empty" | string {
  const check = checkUrl(v);
  if (check !== "ok") return check;
  const u = new URL(v.trim());
  return u.pathname.replace(/\/+$/, "") || u.search ? "Only the address, without a path: https://host" : "ok";
}

function CopyText({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <Tooltip title={copied ? "Copied" : `Copy the ${label}`}>
      <IconButton size="small" aria-label={`Copy the ${label}`}
                  onClick={() => void navigator.clipboard.writeText(text).then(() => {
                    setCopied(true); setTimeout(() => setCopied(false), 1500);
                  })}>
        {copied ? <CheckCircle2 size={15} /> : <Copy size={15} />}
      </IconButton>
    </Tooltip>
  );
}

export default function InboundDialog({ inbound, onClose, onSaved, onChanged }: {
  inbound: A2AInbound; onClose: () => void; onSaved: (state: A2AInbound) => void;
  /** A key was made, switched, renewed or deleted: the dialog stays open. */
  onChanged: (state: A2AInbound) => void;
}) {
  const theme = useTheme();
  const c = inks(theme.palette.mode === "dark");
  const f = inbound.fields;
  const envOf = (k: "public_url" | "service_account") => (f[k].source === "env" ? String(f[k].value) : "");
  const [publicUrl, setPublicUrl] = useState(() =>
    (f.public_url.source === "admin" ? String(f.public_url.value) : "") || String(f.public_url.value || "") || pageOrigin());
  const [account, setAccount] = useState(f.service_account.source === "admin" ? String(f.service_account.value) : "");
  const [on, setOn] = useState<Record<InboundAgent, boolean>>({
    fitgap: Boolean(f.enabled.value), evidence: Boolean(f.evidence_enabled.value),
  });
  const [urlTouched, setUrlTouched] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Keys
  const [keys, setKeys] = useState<A2AKey[]>(inbound.keys);
  const [newName, setNewName] = useState("");
  const [newAgents, setNewAgents] = useState<Record<InboundAgent, boolean>>({ fitgap: true, evidence: true });
  const [made, setMade] = useState<{ key: A2AKey; secret: string } | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);

  const effectiveUrl = publicUrl.trim() || envOf("public_url");
  const effectiveAccount = account.trim() || envOf("service_account");
  const publicCheck = bareOrigin(effectiveUrl);
  const urlError = urlTouched && publicUrl.trim() && publicCheck !== "ok" ? publicCheck : "";
  const base = effectiveUrl.trim().replace(/\/+$/, "");
  const tokenUrl = publicCheck === "ok" ? `${base}/a2a/token` : "";
  const cardOf: Record<InboundAgent, string> = {
    fitgap: `${base}/a2a/fitgap/.well-known/agent-card.json`, evidence: `${base}/a2a/evidence/.well-known/agent-card.json`,
  };

  const callerOk = Boolean(effectiveAccount) && keys.some((k) => k.active);
  const tokenOk = publicCheck === "ok";
  const agentsOk = publicCheck === "ok" && AGENTS.some((a) => on[a]);
  const next = !AGENTS.some((a) => on[a]) ? "Switch on at least one agent."
    : publicCheck !== "ok" ? "Add the public URL."
    : !effectiveAccount ? "Name the account calls run as."
    : !keys.some((k) => k.active) ? "Make a connection key for the calling app." : "";

  const keyCall = async <T extends { inbound: A2AInbound }>(id: string, call: () => Promise<T>): Promise<T | null> => {
    setBusyKey(id); setError(null);
    try {
      const out = await call();
      setKeys(out.inbound.keys);
      onChanged(out.inbound);
      return out;
    } catch (e) {
      setError((e as Error).message);
      return null;
    } finally {
      setBusyKey(null);
    }
  };

  const createKey = async () => {
    const agents = AGENTS.filter((a) => newAgents[a]);
    const out = await keyCall("new", () => admin.createKey({ name: newName.trim(), agents }));
    if (out) {
      setMade({ key: out.key, secret: out.client_secret });
      setNewName("");
    }
  };

  const renew = async (k: A2AKey) => {
    const out = await keyCall(k.client_id, () => admin.renewKeySecret(k.client_id));
    if (out) setMade({ key: out.key, secret: out.client_secret });
  };

  const save = async () => {
    const body: InboundSave = { enabled: on.fitgap, evidence_enabled: on.evidence };
    const url = publicUrl.trim().replace(/\/+$/, "");
    // The public URL as it stands in .env stays in .env, so a later .env change still counts.
    if (url && !(f.public_url.source === "env" && url === String(f.public_url.value).replace(/\/+$/, ""))) {
      body.public_url = url;
    }
    if (account.trim()) body.service_account = account.trim();
    setSaving(true);
    try {
      onSaved(await admin.updateInbound(body));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const mono = { fontFamily: MONO, fontSize: 13.5, wordBreak: "break-all" } as const;

  return (
    <Dialog open onClose={onClose} maxWidth="lg" fullWidth
            slotProps={{ paper: { sx: { borderRadius: "14px", bgcolor: "background.paper", backgroundImage: "none" } } }}>
      <Stack direction="row" sx={{ alignItems: "flex-start", px: { xs: 3, md: 5 }, pt: 3.5 }}>
        <Box sx={{ flex: 1 }}>
          <Typography sx={{ fontSize: 24, fontWeight: 600, letterSpacing: "-0.01em" }}>
            Our agents over A2A
          </Typography>
          <Typography sx={{ fontSize: 15.5, color: c.label, mt: 0.75, maxWidth: 760 }}>
            Other agents call the Fit-Gap Copilot and the Evidence Agent with a token from this application's own
            token endpoint, bought with a connection key made below. A field left blank keeps its value from .env.
          </Typography>
        </Box>
        <IconButton onClick={onClose} aria-label="Close" sx={{ color: c.label, mt: -0.5 }}><X size={18} /></IconButton>
      </Stack>

      <Box sx={{ px: { xs: 3, md: 5 }, pt: 4, pb: 3, overflowY: "auto" }}>
        {error && <Alert severity="error" sx={{ mb: 2 }} onClose={() => setError(null)}>{error}</Alert>}
        <Path c={c}>
          {/* who calls */}
          <Box>
            <Place icon={Cloud} done={callerOk} next c={c}>The app on SAP BTP</Place>
            <Stack spacing={2.5} sx={fieldSx}>
              <TextField variant="standard" label="Calls run as" value={account} slotProps={code}
                         placeholder={envOf("service_account") ? `From .env: ${envOf("service_account")}` : "a2a-service"}
                         helperText="An ordinary account here, not an Admin. Every key's runs belong to it."
                         onChange={(e) => setAccount(e.target.value)} />
              <Typography sx={{ fontSize: 14, color: c.label, lineHeight: 1.55 }}>
                The calling app signs in with a connection key: a client ID and secret made under
                <b> Connection keys</b> below.
              </Typography>
            </Stack>
          </Box>

          {/* the token */}
          <Box>
            <Place icon={KeyRound} done={tokenOk} next c={c}>Token</Place>
            <Stack spacing={1.5} sx={fieldSx}>
              <Typography sx={{ fontSize: 14, fontWeight: 600 }}>Token URL</Typography>
              <Stack direction="row" sx={{ alignItems: "center" }}>
                <Typography sx={{ ...mono, flex: 1 }}>{tokenUrl || "Add the public URL first"}</Typography>
                {tokenUrl && <CopyText text={tokenUrl} label="token URL" />}
              </Stack>
              <Typography sx={{ fontSize: 14, color: c.label, lineHeight: 1.55 }}>
                OAuth 2.0 client credentials. In a BTP Destination: authentication
                <b> OAuth2ClientCredentials</b>, this Token Service URL, and a key's client ID and secret. A token
                lasts {Math.round(inbound.token_seconds / 60)} minutes.
              </Typography>
            </Stack>
          </Box>

          {/* the agents */}
          <Box>
            <Place icon={BotMessageSquare} done={agentsOk} c={c}>Our agents</Place>
            <Stack spacing={2.5} sx={fieldSx}>
              <TextField variant="standard" label="Public URL" required value={publicUrl} slotProps={code}
                         placeholder={envOf("public_url") ? `From .env: ${envOf("public_url")}` : "https://solvay-sparkai.ivolve.cloud"}
                         error={Boolean(urlError)}
                         helperText={urlError || "The address callers reach, without a path"}
                         onChange={(e) => { setPublicUrl(e.target.value); setUrlTouched(true); }} />
              {AGENTS.map((a) => (
                <Box key={a}>
                  <FormControlLabel sx={{ ml: -1 }}
                    control={<Switch checked={on[a]} onChange={(e) => setOn((x) => ({ ...x, [a]: e.target.checked }))} />}
                    label={<Typography sx={{ fontSize: 15, fontWeight: 600 }}>{inbound.agents[a].label}</Typography>} />
                  {publicCheck === "ok" && (
                    <Stack direction="row" sx={{ alignItems: "center", pl: 0.5 }}>
                      <Typography sx={{ ...mono, fontSize: 12.5, color: c.label, flex: 1 }}>{cardOf[a]}</Typography>
                      <CopyText text={cardOf[a]} label={`${inbound.agents[a].label}'s Agent Card URL`} />
                    </Stack>
                  )}
                  {publicCheck === "ok" && a === "fitgap" && (
                    <Typography sx={{ fontSize: 12, color: c.label, pl: 0.5 }}>
                      Callers set up earlier can keep using {base}/.well-known/agent-card.json and /a2a.
                    </Typography>
                  )}
                </Box>
              ))}
            </Stack>
          </Box>
        </Path>

        {/* connection keys */}
        <Box sx={{ mt: 2, pt: 3, borderTop: `1px solid ${c.ground}` }}>
          <Typography sx={{ fontSize: 18, fontWeight: 600 }}>Connection keys</Typography>
          <Typography sx={{ fontSize: 14, color: c.label, mt: 0.5, mb: 2 }}>
            One per calling app. A key may call only the agents ticked on it. Switching a key off, giving it a new
            secret or deleting it ends its tokens at once.
          </Typography>

          {made && (
            <Alert severity="success" sx={{ mb: 2 }} onClose={() => setMade(null)}>
              <Typography sx={{ fontSize: 14, fontWeight: 600, mb: 1 }}>
                Copy the secret now. It is not stored and won't be shown again.
              </Typography>
              <Stack spacing={0.5}>
                <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
                  <Typography sx={{ fontSize: 13.5, width: 90 }}>Client ID</Typography>
                  <Typography sx={mono}>{made.key.client_id}</Typography>
                  <CopyText text={made.key.client_id} label="client ID" />
                </Stack>
                <Stack direction="row" spacing={1} sx={{ alignItems: "center" }}>
                  <Typography sx={{ fontSize: 13.5, width: 90 }}>Secret</Typography>
                  <Typography sx={mono}>{made.secret}</Typography>
                  <CopyText text={made.secret} label="secret" />
                </Stack>
              </Stack>
            </Alert>
          )}

          <Stack spacing={1}>
            {keys.map((k) => (
              <Stack key={k.client_id} direction={{ xs: "column", md: "row" }} spacing={1.5}
                     sx={{ alignItems: { md: "center" }, py: 1, borderBottom: `1px solid ${c.ground}`,
                           opacity: k.active ? 1 : 0.6 }}>
                <Box sx={{ flex: 1, minWidth: 0 }}>
                  <Typography sx={{ fontSize: 15, fontWeight: 600 }}>{k.name}</Typography>
                  <Typography sx={{ ...mono, fontSize: 12.5, color: c.label }}>
                    {k.client_id} · {k.last_used_at ? `last token ${new Date(k.last_used_at).toLocaleString()}` : "never used"}
                  </Typography>
                </Box>
                <Stack direction="row" spacing={0.5}>
                  {AGENTS.map((a) => {
                    const has = k.agents.includes(a);
                    const nextAgents = has ? k.agents.filter((x) => x !== a) : [...k.agents, a];
                    return (
                      <Chip key={a} size="small" label={inbound.agents[a].label}
                            variant={has ? "filled" : "outlined"} color={has ? "primary" : "default"}
                            disabled={busyKey === k.client_id || (has && k.agents.length === 1)}
                            onClick={() => void keyCall(k.client_id, () => admin.updateKey(k.client_id, { agents: nextAgents }))} />
                    );
                  })}
                </Stack>
                <Stack direction="row" spacing={0.5} sx={{ alignItems: "center" }}>
                  <Tooltip title={k.active ? "Switch this key off" : "Switch this key on"}>
                    <Switch size="small" checked={k.active} disabled={busyKey === k.client_id}
                            slotProps={{ input: { "aria-label": `${k.name}: switched ${k.active ? "on" : "off"}` } }}
                            onChange={(e) => void keyCall(k.client_id, () => admin.updateKey(k.client_id, { active: e.target.checked }))} />
                  </Tooltip>
                  <Tooltip title="New secret (ends this key's tokens)">
                    <span><IconButton size="small" aria-label={`New secret for ${k.name}`} disabled={busyKey === k.client_id}
                                      onClick={() => void renew(k)}><RefreshCw size={15} /></IconButton></span>
                  </Tooltip>
                  {confirmDelete === k.client_id ? (
                    <Button size="small" color="error" variant="contained" disabled={busyKey === k.client_id}
                            onClick={() => { setConfirmDelete(null); void keyCall(k.client_id, () => admin.deleteKey(k.client_id)); }}>
                      Delete
                    </Button>
                  ) : (
                    <Tooltip title="Delete this key">
                      <IconButton size="small" aria-label={`Delete ${k.name}`} onClick={() => setConfirmDelete(k.client_id)}>
                        <Trash2 size={15} />
                      </IconButton>
                    </Tooltip>
                  )}
                </Stack>
              </Stack>
            ))}
            {keys.length === 0 && (
              <Typography sx={{ fontSize: 14, color: c.label }}>No keys yet. Make one for each app that calls.</Typography>
            )}
          </Stack>

          <Stack direction={{ xs: "column", md: "row" }} spacing={2} sx={{ alignItems: { md: "flex-end" }, mt: 2 }}>
            <TextField variant="standard" label="New key for" value={newName} placeholder="BTP app (dev)"
                       sx={{ ...fieldSx, flex: 1, maxWidth: 360 }} slotProps={{ inputLabel: { shrink: true } }}
                       onChange={(e) => setNewName(e.target.value)} />
            <Stack direction="row">
              {AGENTS.map((a) => (
                <FormControlLabel key={a} label={inbound.agents[a].label}
                  control={<Checkbox size="small" checked={newAgents[a]}
                                     onChange={(e) => setNewAgents((x) => ({ ...x, [a]: e.target.checked }))} />} />
              ))}
            </Stack>
            <Button variant="outlined" color="inherit" startIcon={busyKey === "new" ? <CircularProgress size={14} /> : <Plus size={14} />}
                    disabled={!newName.trim() || !AGENTS.some((a) => newAgents[a]) || busyKey === "new"}
                    sx={{ borderColor: c.ground }} onClick={() => void createKey()}>
              Make key
            </Button>
          </Stack>
        </Box>
      </Box>

      <Stack direction="row" spacing={2} sx={{ alignItems: "center", px: { xs: 3, md: 5 }, py: 2,
                                               borderTop: `1px solid ${c.ground}` }}>
        <Box sx={{ flex: 1 }} />
        {next && (
          <Typography sx={{ fontSize: 14.5, color: c.label, display: { xs: "none", sm: "block" } }}>{next}</Typography>
        )}
        <Button onClick={onClose} color="inherit" sx={{ color: "text.primary", fontSize: 15 }}>Cancel</Button>
        <Button variant="contained" disableElevation onClick={save} disabled={saving}
                startIcon={saving ? <CircularProgress size={14} color="inherit" /> : undefined}
                sx={{ px: 2.75, fontSize: 15, bgcolor: "text.primary", color: "background.paper",
                      "&:hover": { bgcolor: "text.primary", opacity: 0.88 } }}>
          Save changes
        </Button>
      </Stack>
    </Dialog>
  );
}
