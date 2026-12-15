/** "Edit" on the inbound panel of Admin › Integrations: the settings of the
 *  Copilot's own A2A endpoint, which other agents (an app on SAP BTP) call.
 *
 *  The same three-stop path as the connection form (ConnectionPath.tsx), in
 *  the direction this call travels: the app on SAP BTP, its XSUAA sign-in,
 *  then the Copilot. A field left blank keeps the A2A_* value from .env,
 *  shown as its placeholder. Nothing here is secret: the Copilot checks tokens
 *  against XSUAA's public keys. Saved settings apply on the next request,
 *  with no restart (backend/integrations/inbound.py). */
import {
  Alert, Box, Button, CircularProgress, Collapse, Dialog, IconButton, Stack, Switch, TextField, Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { BotMessageSquare, Cloud, KeyRound, X } from "lucide-react";
import { useState } from "react";

import { admin, type A2AInbound, type InboundField, type InboundSave } from "../../api";
import { checkUrl, code, fieldSx, readServiceKey } from "./ConnectionDialog";
import { inks, Path, Place } from "./ConnectionPath";

type Text = Exclude<InboundField, "enabled">;
/** Typed in as they are. The sign-in settings are worked out from three
 *  values the BTP team sends instead (see SignIn below). */
const TEXT: Text[] = ["public_url", "service_account", "allowed_users", "user_claim"];

/** The service key's url, from a stored JWKS URL or issuer. */
const xsuaaFrom = (jwks: string, issuer: string) =>
  (jwks.replace(/\/token_keys\/?$/, "") || issuer.replace(/\/oauth\/token\/?$/, "")).replace(/\/+$/, "");
/** "fitgap.run" from "spark-spine!t42.fitgap.run". */
const scopeName = (full: string, app: string) => (app && full.startsWith(`${app}.`) ? full.slice(app.length + 1) : full);
/** "spark-spine!t42.fitgap.run" from "fitgap.run"; a full scope stays as it is. */
const fullScope = (name: string, app: string) => (!app || name.startsWith(`${app}.`) || name.includes("!") ? name : `${app}.${name}`);

type SignIn = { xsuaa: string; xsapp: string; scope: string };

/** One person per line on the page; the server keeps them comma-separated. */
const toLines = (v: string) => v.split(",").map((s) => s.trim()).filter(Boolean).join("\n");

/** The address this page is open on, which is where callers reach the Copilot. */
const pageOrigin = () => (typeof window === "undefined" ? "" : window.location.origin);

function bareOrigin(v: string): "ok" | "empty" | string {
  const check = checkUrl(v);
  if (check !== "ok") return check;
  const u = new URL(v.trim());
  return u.pathname.replace(/\/+$/, "") || u.search ? "Only the address, without a path: https://host" : "ok";
}

export default function InboundDialog({ inbound, onClose, onSaved }: {
  inbound: A2AInbound; onClose: () => void; onSaved: (state: A2AInbound) => void;
}) {
  const theme = useTheme();
  const c = inks(theme.palette.mode === "dark");
  const f = inbound.fields;
  const [form, setForm] = useState<Record<Text, string>>(() => {
    const out = {} as Record<Text, string>;
    for (const k of TEXT) {
      const v = f[k].source === "admin" ? String(f[k].value) : "";
      out[k] = k === "allowed_users" ? toLines(v) : v;
    }
    // The public URL is already known: the one in force, or else the address
    // this page is open on. Show it filled in rather than ask for it.
    if (!out.public_url) out.public_url = String(f.public_url.value || "") || pageOrigin();
    return out;
  });
  const stored = (k: Text) => (f[k].source === "admin" ? String(f[k].value) : "");
  const envOf = (k: Text) => (f[k].source === "env" ? String(f[k].value) : "");
  const [signIn, setSignIn] = useState<SignIn>(() => ({
    xsuaa: xsuaaFrom(stored("jwks_url"), stored("issuer")),
    xsapp: stored("audience"),
    scope: scopeName(stored("required_scope"), stored("audience") || envOf("audience")),
  }));
  const envSignIn: SignIn = {
    xsuaa: xsuaaFrom(envOf("jwks_url"), envOf("issuer")),
    xsapp: envOf("audience"),
    scope: scopeName(envOf("required_scope"), signIn.xsapp || envOf("audience")),
  };
  const sign = (k: keyof SignIn) => signIn[k].trim() || envSignIn[k];
  const setSign = (k: keyof SignIn, v: string) => { setSignIn((x) => ({ ...x, [k]: v })); setSignTouched(true); };
  const [signTouched, setSignTouched] = useState(false);
  const [enabled, setEnabled] = useState(Boolean(f.enabled.value));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pasteOpen, setPasteOpen] = useState(false);
  const [pasted, setPasted] = useState("");
  const [pasteError, setPasteError] = useState<string | null>(null);
  const [claimOpen, setClaimOpen] = useState(false);
  const [touched, setTouched] = useState<Partial<Record<Text, boolean>>>({});

  const set = (k: Text, v: string) => { setForm((x) => ({ ...x, [k]: v })); setTouched((t) => ({ ...t, [k]: true })); };
  /** .env's value, when the page leaves the field blank. */
  const fromEnv = (k: Text) => (f[k].source === "env" ? String(f[k].value) : "");
  const effective = (k: Text) => form[k].trim() || fromEnv(k);
  const placeholder = (k: Text, example: string) => {
    const env = fromEnv(k);
    return env ? `From .env: ${env}` : example;
  };

  const publicCheck = bareOrigin(effective("public_url"));
  const urlError = (k: Text, check: string) => (touched[k] && form[k].trim() && check !== "ok" ? check : "");
  const xsuaaCheck = checkUrl(sign("xsuaa"));
  const xsuaaError = signTouched && signIn.xsuaa.trim() && xsuaaCheck !== "ok" ? xsuaaCheck : "";

  const callerOk = Boolean(effective("service_account") || effective("allowed_users"));
  const signInOk = xsuaaCheck === "ok" && Boolean(sign("xsapp") && sign("scope"));
  const copilotOk = publicCheck === "ok";
  const next = !callerOk ? "Name the account that calls run as."
    : xsuaaCheck !== "ok" ? "Add the XSUAA URL."
    : !sign("xsapp") ? "Add the xsappname."
    : !sign("scope") ? "Add the scope name."
    : !copilotOk ? "Add the public URL." : "";

  const base = effective("public_url").trim().replace(/\/+$/, "");

  const applyKey = () => {
    const key = readServiceKey(pasted);
    if (typeof key === "string") { setPasteError(key); return; }
    setSignIn((x) => ({ ...x, xsuaa: key.url.replace(/\/+$/, ""), xsapp: key.xsappname || x.xsapp }));
    setSignTouched(true);
    setPasted(""); setPasteError(null); setPasteOpen(false);
  };

  const save = async () => {
    const body: InboundSave = { enabled };
    for (const k of TEXT) {
      const v = k === "allowed_users" ? form[k].split(/[\n,]/).map((s) => s.trim()).filter(Boolean).join(", ") : form[k].trim();
      // The public URL as it stands in .env stays in .env, so a later .env change still counts.
      if (k === "public_url" && f.public_url.source === "env"
          && v.replace(/\/+$/, "") === String(f.public_url.value).replace(/\/+$/, "")) continue;
      if (v) body[k] = v;
    }
    // The sign-in settings, worked out from what the BTP team sends.
    const url = signIn.xsuaa.trim().replace(/\/+$/, "");
    if (url) {
      body.jwks_url = `${url}/token_keys`;
      body.issuer = `${url}/oauth/token`;
      body.token_url = `${url}/oauth/token`;
    }
    if (signIn.xsapp.trim()) body.audience = signIn.xsapp.trim();
    if (signIn.scope.trim()) body.required_scope = fullScope(signIn.scope.trim(), sign("xsapp"));
    setSaving(true);
    try {
      onSaved(await admin.updateInbound(body));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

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
            Fit-Gap Copilot as an A2A agent
          </Typography>
          <Typography sx={{ fontSize: 15.5, color: c.label, mt: 0.75, maxWidth: 720 }}>
            Every call from another agent passes through these three places. A field left blank keeps its value
            from .env. Saved settings apply to the next call, with no restart.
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
              <TextField variant="standard" label="Calls run as" value={form.service_account}
                         placeholder={placeholder("service_account", "btp-knowledge-app")} slotProps={code}
                         helperText="An ordinary account here, not an Admin. Used when the token carries no person."
                         onChange={(e) => set("service_account", e.target.value)} />
              <TextField variant="standard" label="People who may call as themselves" value={form.allowed_users}
                         multiline minRows={2} maxRows={6} slotProps={code}
                         placeholder={placeholder("allowed_users", "sap.custom:maria@solvay.com=maria")}
                         helperText="One per line: origin:user_name=local account"
                         onChange={(e) => set("allowed_users", e.target.value)} />
              <Box>
                <Box component="button" type="button" sx={quietLink} aria-expanded={claimOpen}
                     onClick={() => setClaimOpen((o) => !o)}>
                  The person is read from the {effective("user_claim") || "user_name"} claim
                </Box>
                <Collapse in={claimOpen}>
                  <TextField variant="standard" label="Token claim that names the person" value={form.user_claim}
                             placeholder={placeholder("user_claim", "user_name (default)")} slotProps={code}
                             helperText="Change only if the BTP team says so" sx={{ ...fieldSx, mt: 2, width: "100%" }}
                             onChange={(e) => set("user_claim", e.target.value)} />
                </Collapse>
              </Box>
            </Stack>
          </Box>

          {/* XSUAA sign-in */}
          <Box>
            <Place icon={KeyRound} done={signInOk} next c={c}>XSUAA sign-in</Place>
            <Stack spacing={2.5} sx={fieldSx}>
              <Box>
                <Box component="button" type="button" sx={quietLink} aria-expanded={pasteOpen}
                     onClick={() => setPasteOpen((o) => !o)}>
                  Paste the service key instead
                </Box>
                <Collapse in={pasteOpen}>
                  <Stack spacing={1} sx={{ mt: 1.5 }}>
                    <TextField variant="standard" multiline minRows={4} maxRows={10} value={pasted}
                               placeholder='{ "url": "https://…", "xsappname": "…", … }' slotProps={code}
                               error={Boolean(pasteError)}
                               helperText={pasteError || "Fills the XSUAA URL and xsappname. Nothing else is read or kept."}
                               onChange={(e) => { setPasted(e.target.value); setPasteError(null); }} />
                    <Box>
                      <Button size="small" variant="outlined" color="inherit" disabled={!pasted.trim()} onClick={applyKey}
                              sx={{ borderColor: c.ground }}>Fill in the sign-in</Button>
                    </Box>
                  </Stack>
                </Collapse>
              </Box>
              <TextField variant="standard" label="XSUAA URL" required value={signIn.xsuaa} slotProps={code}
                         placeholder={envSignIn.xsuaa ? `From .env: ${envSignIn.xsuaa}` : "https://<subdomain>.authentication.<region>.hana.ondemand.com"}
                         error={Boolean(xsuaaError)}
                         helperText={xsuaaError || "The url in the service key"}
                         onChange={(e) => setSign("xsuaa", e.target.value)} />
              <TextField variant="standard" label="xsappname" required value={signIn.xsapp} slotProps={code}
                         placeholder={envSignIn.xsapp ? `From .env: ${envSignIn.xsapp}` : "spark-spine!t42"}
                         helperText="The xsappname in the service key"
                         onChange={(e) => setSign("xsapp", e.target.value)} />
              <TextField variant="standard" label="Scope name" required value={signIn.scope} slotProps={code}
                         placeholder={envSignIn.scope ? `From .env: ${envSignIn.scope}` : "fitgap.run"}
                         helperText={sign("xsapp") && sign("scope")
                           ? `Callers need the scope ${fullScope(sign("scope"), sign("xsapp"))}`
                           : "The scope the BTP app is granted, from the BTP team"}
                         onChange={(e) => setSign("scope", e.target.value)} />
            </Stack>
          </Box>

          {/* the Copilot */}
          <Box>
            <Place icon={BotMessageSquare} done={copilotOk} c={c}>Fit-Gap Copilot</Place>
            <Stack spacing={2.5} sx={fieldSx}>
              <TextField variant="standard" label="Public URL" required value={form.public_url} slotProps={code}
                         placeholder={placeholder("public_url", "https://solvay-sparkai.ivolve.cloud")}
                         error={Boolean(urlError("public_url", publicCheck))}
                         helperText={urlError("public_url", publicCheck)
                           || (copilotOk
                             ? `Agent Card: ${base}/.well-known/agent-card.json${f.public_url.source === "env" && form.public_url.trim() === String(f.public_url.value) ? " (from .env)" : ""}`
                             : "The address callers reach, without a path")}
                         onChange={(e) => set("public_url", e.target.value)} />
              <Typography sx={{ fontSize: 14, color: c.label, lineHeight: 1.55 }}>
                Give the Agent Card URL to the team on SAP BTP. The card tells their app where to send questions
                and which token to bring. Plain http works only for localhost.
              </Typography>
            </Stack>
          </Box>
        </Path>
      </Box>

      <Stack direction="row" spacing={2} sx={{ alignItems: "center", px: { xs: 3, md: 5 }, py: 2,
                                               borderTop: `1px solid ${c.ground}` }}>
        <Stack direction="row" sx={{ alignItems: "center", ml: -1 }}>
          <Switch checked={enabled} onChange={(e) => setEnabled(e.target.checked)}
                  slotProps={{ input: { "aria-label": "Accept calls from other agents" } }} />
          <Typography sx={{ fontSize: 15 }}>{enabled ? "Accept calls from other agents" : "Calls from other agents are refused"}</Typography>
        </Stack>
        <Box sx={{ flex: 1 }} />
        {enabled && next && (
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
