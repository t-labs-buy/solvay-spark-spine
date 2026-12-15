/** Admin › Integrations: A2A in both directions.
 *
 *    Inbound      our own A2A agents (Fit-Gap Copilot, Evidence Agent) and the
 *                 connection keys other agents call them with:
 *                 its status and Agent Card URL; "Set up" / "Edit" opens
 *                 InboundDialog.tsx. Saved settings win over A2A_* in .env and
 *                 apply without a restart.
 *    Connections  the agents the Copilot calls (backend/integrations/a2a_agents.py),
 *                 each one a tool for its agents. "New A2A connection" opens
 *                 the form; each row can be tested, edited or deleted.
 *
 *  The form itself is ConnectionDialog.tsx. */
import {
  Alert, Box, Button, Chip, CircularProgress, Dialog, DialogActions, DialogContent, DialogTitle,
  IconButton, Stack, Table, TableBody, TableCell, TableHead, TableRow, TextField,
  Tooltip, Typography,
} from "@mui/material";
import { CheckCircle2, Copy, Pencil, PlugZap, Plus, Trash2, XCircle } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import {
  admin, type A2ACheck, type A2AConnection, type A2AInbound, type Integrations,
} from "../../api";
import { Empty, MONO, Panel } from "../quality/parts";
import ConnectionDialog from "./ConnectionDialog";
import InboundDialog from "./InboundDialog";

const STEP_LABEL = { settings: "Settings", token: "Token", card: "Agent Card", message: "Test question" };
const host = (url: string) => { try { return new URL(url).host; } catch { return url; } };

function Status({ c }: { c: A2AConnection }) {
  if (c.enabled) return <Chip size="small" color="success" label="Active" />;
  if (c.switched_on) {
    return (
      <Tooltip title={c.problems.join("; ")}>
        <Chip size="small" color="warning" label="Incomplete" />
      </Tooltip>
    );
  }
  return <Chip size="small" variant="outlined" label="Off" />;
}

export default function IntegrationsView({ active }: { active: boolean }) {
  const [data, setData] = useState<Integrations | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState<A2AConnection | "new" | null>(null);
  const [testing, setTesting] = useState<A2AConnection | null>(null);
  const [deleting, setDeleting] = useState<A2AConnection | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [editingInbound, setEditingInbound] = useState(false);

  const load = useCallback(() => {
    admin.integrations().then((d) => { setData(d); setError(null); }).catch((e) => setError((e as Error).message));
  }, []);
  useEffect(() => { if (active) load(); }, [active, load]);

  if (!data) return error ? <Alert severity="error">{error}</Alert> : <CircularProgress size={18} />;

  return (
    <Stack spacing={1.5}>
      {error && <Alert severity="error" onClose={() => setError(null)}>{error}</Alert>}
      {notice && <Alert severity="success" onClose={() => setNotice(null)}>{notice}</Alert>}

      <InboundCard inbound={data.inbound} onEdit={() => setEditingInbound(true)} />
      {editingInbound && (
        <InboundDialog inbound={data.inbound} onClose={() => setEditingInbound(false)}
                       onSaved={(inbound) => {
                         setData((d) => (d ? { ...d, inbound } : d));
                         setEditingInbound(false);
                         setNotice(inbound.mounted ? "Saved. Other agents can call the agents that are switched on."
                           : inbound.switched_on ? "Saved. The agents stay closed until the missing settings are added."
                           : "Saved. Both agents are switched off.");
                       }}
                       onChanged={(inbound) => setData((d) => (d ? { ...d, inbound } : d))} />
      )}

      <Panel title="Agents the Copilot calls (A2A)" pad={false}
             hint={`${data.connections.length} connection${data.connections.length === 1 ? "" : "s"}`}
             actions={<Button size="small" variant="contained" startIcon={<Plus size={14} />}
                              onClick={() => setEditing("new")}>New A2A connection</Button>}>
        {data.connections.length === 0 ? (
          <Box sx={{ px: 2 }}>
            <Empty>
              No connections yet. Add one with <b>New A2A connection</b>: you need the agent's Agent Card URL
              and a service key (token URL, client ID, client secret) from its XSUAA on SAP BTP. No Cloud
              Connector or Destination is needed: this app calls into BTP over https.
            </Empty>
          </Box>
        ) : (
          <Box sx={{ overflowX: "auto" }}>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>Agent</TableCell>
                  <TableCell>Status</TableCell>
                  <TableCell>Tool</TableCell>
                  <TableCell>Agent Card</TableCell>
                  <TableCell>Secret</TableCell>
                  <TableCell>Last change</TableCell>
                  <TableCell />
                </TableRow>
              </TableHead>
              <TableBody>
                {data.connections.map((c) => (
                  <TableRow key={c.id} hover>
                    <TableCell>
                      <Typography sx={{ fontSize: 13, fontWeight: 600 }}>{c.name}</Typography>
                      {c.fields.description.value && (
                        <Typography sx={{ fontSize: 12, color: "text.secondary", maxWidth: 360 }}>
                          {String(c.fields.description.value)}
                        </Typography>
                      )}
                    </TableCell>
                    <TableCell><Status c={c} /></TableCell>
                    <TableCell sx={{ fontFamily: MONO, fontSize: 12 }}>{c.tool}</TableCell>
                    <TableCell sx={{ fontFamily: MONO, fontSize: 12 }}>
                      {c.fields.card_url.value ? host(String(c.fields.card_url.value)) : "–"}
                    </TableCell>
                    <TableCell sx={{ fontSize: 12.5 }}>
                      {c.secret.unreadable ? <Chip size="small" color="error" label="unreadable" />
                        : c.secret.set ? (c.secret.source === "env" ? "from .env" : "stored") : "not set"}
                    </TableCell>
                    <TableCell sx={{ fontSize: 12.5, color: "text.secondary" }}>
                      {c.env_only ? "set in .env"
                        : c.updated_at ? `${new Date(c.updated_at).toLocaleString()} · ${c.updated_by}` : "–"}
                    </TableCell>
                    <TableCell align="right" sx={{ whiteSpace: "nowrap" }}>
                      <Tooltip title="Test connection">
                        <IconButton size="small" onClick={() => setTesting(c)}><PlugZap size={16} /></IconButton>
                      </Tooltip>
                      <Tooltip title="Edit">
                        <IconButton size="small" onClick={() => setEditing(c)}><Pencil size={16} /></IconButton>
                      </Tooltip>
                      <Tooltip title={c.env_only ? "Set in the server's .env: remove it there" : "Delete"}>
                        <span>
                          <IconButton size="small" disabled={c.env_only} onClick={() => setDeleting(c)}>
                            <Trash2 size={16} />
                          </IconButton>
                        </span>
                      </Tooltip>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </Box>
        )}
      </Panel>

      {editing && (
        <ConnectionDialog connection={editing === "new" ? null : editing} canStoreSecret={data.can_store_secret}
                          defaults={data.defaults} takenIds={data.connections.map((c) => c.id)}
                          onClose={() => setEditing(null)}
                          onSaved={(c, created) => {
                            setEditing(null); load();
                            setNotice(`${created ? "Added" : "Saved"} ${c.name}. ${c.enabled
                              ? `The agents can now call it as ${c.tool}.`
                              : "It is not offered to the agents until it is switched on and complete."}`);
                          }} />
      )}
      {testing && <TestDialog connection={testing} onClose={() => setTesting(null)} />}
      {deleting && (
        <Dialog open onClose={() => setDeleting(null)}>
          <DialogTitle sx={{ fontSize: 16 }}>Delete {deleting.name}?</DialogTitle>
          <DialogContent>
            <Typography sx={{ fontSize: 13.5 }}>
              The agents stop calling it at once, and its stored settings and secret are removed. Past runs
              keep the answers it gave.
              {deleting.id === "knowledge_agent" && " If the server's .env also configures it, it comes back from there."}
            </Typography>
          </DialogContent>
          <DialogActions>
            <Button onClick={() => setDeleting(null)}>Cancel</Button>
            <Button color="error" variant="contained" onClick={async () => {
              const c = deleting;
              setDeleting(null);
              try {
                const r = await admin.deleteA2A(c.id);
                setNotice(r.still_in_env ? `Removed the saved settings for ${c.name}; it is still set in .env.`
                                         : `Deleted ${c.name}.`);
                load();
              } catch (e) { setError((e as Error).message); }
            }}>Delete</Button>
          </DialogActions>
        </Dialog>
      )}
    </Stack>
  );
}

// --- inbound ------------------------------------------------------------------
// Only what an Admin acts on: which of our agents other agents can call, the
// Agent Card URLs to hand the BTP team once they are live, and the button
// that opens the form (InboundDialog.tsx), which holds every setting and the
// connection keys.

function CardLine({ label, url }: { label: string; url: string }) {
  const [copied, setCopied] = useState(false);
  const copy = () => {
    void navigator.clipboard.writeText(url).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    });
  };
  return (
    <Stack direction="row" spacing={1.5} sx={{ alignItems: "center", flexWrap: "wrap", rowGap: 0.5 }}>
      <Typography sx={{ fontSize: 14, fontWeight: 600, minWidth: 130 }}>{label}</Typography>
      <Typography sx={{ fontFamily: MONO, fontSize: 13.5, wordBreak: "break-all" }}>{url}</Typography>
      <Button size="small" startIcon={copied ? <CheckCircle2 size={14} /> : <Copy size={14} />} onClick={copy}>
        {copied ? "Copied" : "Copy"}
      </Button>
    </Stack>
  );
}

function InboundCard({ inbound, onEdit }: { inbound: A2AInbound; onEdit: () => void }) {
  const configured = inbound.switched_on || inbound.keys.length > 0
    || Object.entries(inbound.fields).some(([k, f]) => !["enabled", "evidence_enabled"].includes(k) && f.source !== "default");
  const live = (["fitgap", "evidence"] as const).filter((a) => inbound.agents[a].mounted);
  const keys = inbound.keys.filter((k) => k.active).length;
  const chip = inbound.mounted
    ? <Chip size="small" color="success" label="Live" />
    : inbound.switched_on
      ? <Chip size="small" color="warning" label="Not finished" />
      : <Chip size="small" variant="outlined" label="Off" />;
  return (
    <Panel title="Our agents over A2A (inbound)"
           hint={`${keys} connection key${keys === 1 ? "" : "s"}`}
           actions={<>{chip}
             <Button size="small" variant={inbound.mounted ? "outlined" : "contained"}
                     startIcon={inbound.mounted || configured ? <Pencil size={14} /> : <Plus size={14} />}
                     onClick={onEdit}>
               {inbound.mounted ? "Edit" : configured ? "Continue setup" : "Set up"}
             </Button></>}>
      {inbound.mounted ? (
        <Stack spacing={1}>
          <Typography sx={{ fontSize: 14 }}>
            Apps on SAP BTP can call {live.map((a) => inbound.agents[a].label).join(" and ")}. Give them the Agent
            Card URL and a connection key; tokens come from {inbound.token_url}.
          </Typography>
          {live.map((a) => <CardLine key={a} label={inbound.agents[a].label} url={inbound.agents[a].card_url} />)}
        </Stack>
      ) : inbound.switched_on ? (
        <Typography sx={{ fontSize: 14, color: "text.secondary" }}>
          Switched on, but other agents can't call yet: {inbound.problems.length} setting
          {inbound.problems.length === 1 ? " is" : "s are"} missing. Continue setup to add {inbound.problems.length === 1 ? "it" : "them"}.
        </Typography>
      ) : (
        <Typography sx={{ fontSize: 14, color: "text.secondary" }}>
          {configured ? "Switched off. Other agents can't call the Fit-Gap Copilot or the Evidence Agent."
            : "Let an app on SAP BTP call the Fit-Gap Copilot and the Evidence Agent. You make its connection key here; no XSUAA is needed."}
        </Typography>
      )}
    </Panel>
  );
}

// --- the test -----------------------------------------------------------------

function TestDialog({ connection, onClose }: { connection: A2AConnection; onClose: () => void }) {
  const [question, setQuestion] = useState("");
  const [running, setRunning] = useState(false);
  const [check, setCheck] = useState<A2ACheck | null>(null);
  const [error, setError] = useState<string | null>(null);

  const run = async () => {
    setRunning(true); setCheck(null);
    try { setCheck(await admin.testA2A(connection.id, question)); setError(null); }
    catch (e) { setError((e as Error).message); }
    finally { setRunning(false); }
  };

  return (
    <Dialog open onClose={onClose} maxWidth="md" fullWidth>
      <DialogTitle sx={{ fontSize: 16 }}>Test {connection.name}</DialogTitle>
      <DialogContent dividers>
        <Typography sx={{ fontSize: 13, color: "text.secondary", mb: 1.5 }}>
          Fetches a fresh token and reads the Agent Card, using the saved settings. With a question, it also
          sends one real message.
        </Typography>
        {error && <Alert severity="error" sx={{ mb: 1.5 }}>{error}</Alert>}
        <TextField size="small" fullWidth label="Test question (optional)" value={question} autoFocus
                   slotProps={{ inputLabel: { shrink: true } }} placeholder="e.g. What can you answer questions about?"
                   onChange={(e) => setQuestion(e.target.value)}
                   onKeyDown={(e) => { if (e.key === "Enter" && !running) run(); }} />
        {check && (
          <Box sx={{ mt: 1.5 }}>
            {check.steps.map((s) => (
              <Stack key={s.step} direction="row" spacing={1} sx={{ alignItems: "center", py: 0.4 }}>
                {s.ok ? <CheckCircle2 size={15} color="#2e7d32" /> : <XCircle size={15} color="#d32f2f" />}
                <Typography sx={{ fontSize: 13, fontWeight: 600, minWidth: 140 }}>{STEP_LABEL[s.step]}</Typography>
                <Typography sx={{ fontSize: 13, color: "text.secondary" }}>{s.detail}</Typography>
              </Stack>
            ))}
            {check.card && check.card.skills.length > 0 && (
              <Typography sx={{ fontSize: 12.5, color: "text.secondary", mt: 1 }}>
                Skills: {check.card.skills.map((k) => k.name || k.id).join(" · ")}
              </Typography>
            )}
            {check.answer && (
              <Box sx={{ mt: 1, p: 1.5, bgcolor: "action.hover", borderRadius: 1, fontSize: 13, whiteSpace: "pre-wrap",
                         maxHeight: 260, overflow: "auto" }}>{check.answer}</Box>
            )}
          </Box>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Close</Button>
        <Button variant="contained" disabled={running} onClick={run}
                startIcon={running ? <CircularProgress size={14} /> : <PlugZap size={14} />}>Run test</Button>
      </DialogActions>
    </Dialog>
  );
}
