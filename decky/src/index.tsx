// Copyright (C) 2026 loteran
// SPDX-License-Identifier: GPL-3.0-or-later
//
// Arctis Sound Manager for Decky — the Quick Access panel. A remote control:
// every action goes to the backend, which runs the installed asm-cli.

import {
  ButtonItem,
  DropdownItem,
  Field,
  PanelSection,
  PanelSectionRow,
  SliderField,
  ToggleField,
  staticClasses,
} from "@decky/ui";
import { callable, definePlugin, toaster } from "@decky/api";
import { useEffect, useRef, useState } from "react";
import { FaHeadphones } from "react-icons/fa";

type Result = { ok: boolean; error: string };
type Channel = { present: boolean; volume?: number; muted?: boolean };
type Status = {
  daemon: boolean;
  device?: { name: string } | null;
  power?: string;
  status?: Record<string, string | number>;
  channels?: Record<string, Channel> | null;
};
type Presets = {
  mode: string;
  channels: Record<string, { active: string; favorites: string[] }>;
};
type Stream = { app: string; key: string; channel: string | null; saved: string | null };
type State = {
  installed: boolean;
  status?: Status | null;
  presets?: Presets | null;
  streams?: Stream[];
  error?: string;
};

const getState = callable<[], State>("get_state");
const setVolume = callable<[channel: string, value: number], Result>("set_volume");
const setMute = callable<[channel: string, muted: boolean], Result>("set_mute");
const applyPreset = callable<[channel: string, name: string], Result>("apply_preset");
const routeApp = callable<[app: string, channel: string], Result>("route");
const repair = callable<[], Result>("repair");

const LABELS: Record<string, string> = {
  game: "Game", chat: "Chat", media: "Media", aux: "Aux", micro: "Mic", output: "Output",
};
const ROUTABLE = ["game", "chat", "media", "aux"];
const POLL_MS = 2000;
// A slider the user just moved keeps its own value for this long, so a poll
// answered before the new level landed does not make it jump back.
const HOLD_MS = 1500;

function report(what: string, r: Result) {
  if (!r.ok) toaster.toast({ title: "Arctis Sound Manager", body: `${what}: ${r.error || "failed"}` });
}

function Content() {
  const [state, setState] = useState<State | null>(null);
  const [busy, setBusy] = useState<string>("");
  const touched = useRef<Record<string, number>>({});
  const pending = useRef<Record<string, ReturnType<typeof setTimeout>>>({});

  const refresh = async () => {
    try {
      const fresh = await getState();
      setState((prev) => {
        // Keep the level of a slider moved a moment ago: this answer may
        // predate the new volume landing.
        const now = Date.now();
        const freshCh = fresh.status?.channels;
        const prevCh = prev?.status?.channels;
        if (freshCh && prevCh) {
          for (const ch of Object.keys(touched.current)) {
            if (now - touched.current[ch] < HOLD_MS && freshCh[ch] && prevCh[ch]?.volume !== undefined) {
              freshCh[ch] = { ...freshCh[ch], volume: prevCh[ch].volume };
            }
          }
        }
        return fresh;
      });
    } catch (e) {
      setState({ installed: true, error: String(e) });
    }
  };

  useEffect(() => {
    refresh();
    const timer = setInterval(refresh, POLL_MS);   // only while the panel is open
    return () => clearInterval(timer);
  }, []);

  if (state === null) {
    return <PanelSection><PanelSectionRow><Field label="Loading…" /></PanelSectionRow></PanelSection>;
  }
  if (!state.installed) {
    return (
      <PanelSection>
        <PanelSectionRow>
          <Field label="Arctis Sound Manager is not installed"
                 description="Install it from desktop mode: github.com/loteran/Arctis-Sound-Manager" />
        </PanelSectionRow>
      </PanelSection>
    );
  }

  const status = state.status;
  const channels = status?.channels ?? {};
  const presets = state.presets;
  const presentRoutable = ROUTABLE.filter((ch) => channels[ch]?.present);

  const onVolume = (ch: string, value: number) => {
    touched.current[ch] = Date.now();
    setState((s) => s && s.status && s.status.channels ? {
      ...s, status: { ...s.status, channels: { ...s.status.channels, [ch]: { ...s.status.channels[ch], volume: value } } },
    } : s);
    clearTimeout(pending.current[ch]);
    pending.current[ch] = setTimeout(async () => report(LABELS[ch], await setVolume(ch, value)), 150);
  };

  const shownVolume = (ch: string): number => channels[ch]?.volume ?? 0;

  const run = async (key: string, what: string, action: () => Promise<Result>) => {
    setBusy(key);
    try {
      report(what, await action());
    } finally {
      setBusy("");
      refresh();
    }
  };

  const battery = status?.status?.headset_battery_charge;
  const spare = status?.status?.charge_slot_battery_charge;
  const anc = status?.status?.noise_cancelling;

  return (
    <>
      <PanelSection title="Headset">
        <PanelSectionRow>
          <Field label={status?.device?.name ?? "No headset"}
                 description={!status?.daemon ? "The ASM daemon is not running"
                   : `${status?.power === "on" ? "On" : "Off"}`
                     + (battery !== undefined ? ` · battery ${battery}%` : "")
                     + (spare !== undefined ? ` · spare ${spare}%` : "")
                     + (anc !== undefined ? ` · ANC ${anc}` : "")} />
        </PanelSectionRow>
        {state.error ? <PanelSectionRow><Field label="Error" description={state.error} /></PanelSectionRow> : null}
      </PanelSection>

      <PanelSection title="Channels">
        {presentRoutable.map((ch) => (
          <div key={ch}>
            <PanelSectionRow>
              <SliderField
                label={LABELS[ch] + (channels[ch]?.muted ? " (muted)" : "")}
                value={shownVolume(ch)}
                min={0} max={100} step={1} showValue
                onChange={(v: number) => onVolume(ch, v)} />
            </PanelSectionRow>
            <PanelSectionRow>
              <ToggleField label={`Mute ${LABELS[ch]}`} checked={!!channels[ch]?.muted}
                           onChange={(m: boolean) => run(`mute-${ch}`, LABELS[ch], () => setMute(ch, m))} />
            </PanelSectionRow>
          </div>
        ))}
      </PanelSection>

      {presets && presets.mode === "sonar" ? (
        <PanelSection title="EQ presets">
          {["game", "chat", "media", "aux", "micro", "output"]
            .filter((ch) => ch === "micro" || ch === "output" || channels[ch]?.present)
            .map((ch) => {
              const info = presets.channels[ch];
              if (!info) return null;
              const names = Array.from(new Set([info.active, ...info.favorites].filter((n) => n)));
              if (names.length < 2) return null;        // nothing to switch to
              return (
                <PanelSectionRow key={ch}>
                  <DropdownItem label={LABELS[ch]} disabled={busy === `preset-${ch}`}
                    rgOptions={names.map((n) => ({ data: n, label: n }))}
                    selectedOption={info.active}
                    onChange={(o: { data: string }) =>
                      run(`preset-${ch}`, `${LABELS[ch]} preset`, () => applyPreset(ch, o.data))} />
                </PanelSectionRow>
              );
            })}
        </PanelSection>
      ) : null}

      {state.streams && state.streams.length ? (
        <PanelSection title="Apps playing">
          {state.streams.map((st) => (
            <PanelSectionRow key={st.key}>
              <DropdownItem label={st.app} disabled={busy === `route-${st.key}`}
                rgOptions={presentRoutable.map((ch) => ({ data: ch, label: LABELS[ch] }))}
                selectedOption={st.channel ?? st.saved ?? undefined}
                onChange={(o: { data: string }) =>
                  run(`route-${st.key}`, st.app, () => routeApp(st.key, o.data))} />
            </PanelSectionRow>
          ))}
        </PanelSection>
      ) : null}

      <PanelSection>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy === "repair"}
                      onClick={() => run("repair", "Repair", repair)}>
            {busy === "repair" ? "Repairing…" : "Repair audio"}
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>
    </>
  );
}

export default definePlugin(() => ({
  name: "Arctis Sound Manager",
  titleView: <div className={staticClasses.Title}>Arctis Sound Manager</div>,
  content: <Content />,
  icon: <FaHeadphones />,
}));
