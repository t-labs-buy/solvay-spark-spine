/** The path an A2A call travels, drawn the same way in both directions on
 *  Admin › Integrations: three stops, each an icon in a thin circle on one
 *  hairline, with its name under it and an arrow to the next. Under each stop
 *  go the settings that belong to it (ConnectionDialog.tsx, InboundDialog.tsx).
 *  A stop stays plain until its settings are complete, then gets a tick. */
import { Box, Stack, Typography } from "@mui/material";
import { ArrowRight, Check, type LucideIcon } from "lucide-react";
import type { ReactNode } from "react";

/** The secondary text colour is the theme's own, for contrast; only the
 *  hairlines get a lighter grey of their own. */
export function inks(dark: boolean) {
  return dark ? { label: "text.secondary", ground: "#5a6270" } : { label: "text.secondary", ground: "#cfd3d8" };
}
export type Inks = ReturnType<typeof inks>;

export const STOP = 56;

/** One stop on the path. */
export function Place({ icon: Icon, done, next, children, c }: {
  icon: LucideIcon; done: boolean; next?: boolean; children: ReactNode; c: Inks;
}) {
  return (
    <Stack sx={{ alignItems: "center", mb: 3 }}>
      <Box sx={{
        position: "relative", width: STOP, height: STOP, borderRadius: "50%", display: "grid", placeItems: "center",
        bgcolor: "background.paper", border: "1px solid", borderColor: done ? "text.secondary" : c.ground,
        color: done ? "text.primary" : "text.secondary",
        transition: "color .5s ease, border-color .5s ease",
        "@media (prefers-reduced-motion: reduce)": { transition: "none" },
      }}>
        <Icon size={24} strokeWidth={1.35} />
        {done && (
          <Box sx={{
            position: "absolute", right: -2, bottom: -2, width: 18, height: 18, borderRadius: "50%",
            display: "grid", placeItems: "center", bgcolor: "success.main", color: "background.paper",
            border: "2px solid", borderColor: "background.paper",
          }}><Check size={10} strokeWidth={3.5} /></Box>
        )}
      </Box>
      <Stack direction="row" spacing={0.75} sx={{ alignItems: "center", mt: 1.5, color: c.label, maxWidth: "100%" }}>
        <Typography noWrap sx={{ fontSize: 17, fontWeight: 500, color: done ? "text.primary" : "inherit",
                                 letterSpacing: "-0.005em", transition: "color .5s ease" }}>{children}</Typography>
        {next && <ArrowRight size={14} strokeWidth={1.5} style={{ flexShrink: 0 }} />}
      </Stack>
    </Stack>
  );
}

/** Three columns, one per stop, and the line they sit on. */
export function Path({ c, children }: { c: Inks; children: ReactNode }) {
  return (
    <Box sx={{ position: "relative", display: "grid", gridTemplateColumns: { xs: "1fr", md: "repeat(3, minmax(0, 1fr))" },
               columnGap: 6, rowGap: 4,
               // The line the three stops sit on, from the first icon's centre to the last's.
               "&::before": { content: '""', display: { xs: "none", md: "block" }, position: "absolute",
                              top: STOP / 2, left: "calc((100% - 96px) / 6)", right: "calc((100% - 96px) / 6)",
                              borderTop: `1px solid ${c.ground}` } }}>
      {children}
    </Box>
  );
}
