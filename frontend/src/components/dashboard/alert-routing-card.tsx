"use client";

import { useState } from "react";
import { BellOff, Radio } from "lucide-react";
import { api } from "@/lib/api";
import type { Channel, EffectiveRoute, MonitorDetail, RouteMode } from "@/lib/types";
import {
  Button,
  Card,
  CardBody,
  CardHeader,
  ErrorNote,
  Field,
  Select,
  StatusBadge,
} from "@/components/ui";
import { cn } from "@/lib/utils";

type EventKind = "down" | "recovered";
type Mode = RouteMode;

const EVENTS: { key: EventKind; label: string; description: string }[] = [
  {
    key: "down",
    label: "Failure alerts",
    description: "Sent when failures reach the monitor's threshold.",
  },
  {
    key: "recovered",
    label: "Recovery alerts",
    description: "Sent on the first check that passes after an incident.",
  },
];

function initialIds(detail: MonitorDetail, event: EventKind): number[] {
  const raw = event === "down" ? detail.notify_down_channel_ids : detail.notify_recovered_channel_ids;
  const route = detail.routing[event];
  return raw ?? route.effective_channels.map((channel) => channel.id);
}

/**
 * Where a monitor's failure and recovery alerts go. Two events, each with a
 * tri-state rule: the account default, a custom set of channels, or off.
 *
 * The "Effective" line is the server's view of the rule — what a check would
 * actually do right now, including channels that are disabled or deleted.
 */
export function AlertRoutingCard({
  detail,
  channels,
  channelsLoading = false,
  onSaved,
}: {
  detail: MonitorDetail;
  channels: Channel[];
  channelsLoading?: boolean;
  onSaved: () => void;
}) {
  const [modes, setModes] = useState<Record<EventKind, Mode>>({
    down: detail.routing.down.mode,
    recovered: detail.routing.recovered.mode,
  });
  const [selected, setSelected] = useState<Record<EventKind, number[]>>({
    down: initialIds(detail, "down"),
    recovered: initialIds(detail, "recovered"),
  });
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const toggle = (event: EventKind, channelId: number) => {
    setSelected((current) => ({
      ...current,
      [event]: current[event].includes(channelId)
        ? current[event].filter((id) => id !== channelId)
        : [...current[event], channelId],
    }));
  };

  const save = async () => {
    setSaving(true);
    setError(null);
    // null resets to the account default, [] suppresses the event. An event
    // that is still "invalid" is omitted rather than sent as null, so saving
    // the other event cannot silently widen a corrupt rule to every channel.
    const body: Record<string, unknown> = {};
    const rule = (mode: Mode, ids: number[]) =>
      mode === "custom" ? ids : mode === "suppress" ? [] : null;
    if (modes.down !== "invalid") body.notify_down_channel_ids = rule(modes.down, selected.down);
    if (modes.recovered !== "invalid") {
      body.notify_recovered_channel_ids = rule(modes.recovered, selected.recovered);
    }
    try {
      await api.updateMonitor(detail.id, body);
      onSaved();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      // Reload so the still-active previous rule is shown, not the rejected one.
      onSaved();
    } finally {
      setSaving(false);
    }
  };

  const dirty =
    EVENTS.some((event) => modes[event.key] !== detail.routing[event.key].mode) ||
    EVENTS.some(
      (event) =>
        modes[event.key] === "custom" &&
        JSON.stringify([...selected[event.key]].sort()) !==
          JSON.stringify([...initialIds(detail, event.key)].sort()),
    );

  const canSave =
    EVENTS.every((event) => modes[event.key] !== "custom" || selected[event.key].length > 0);

  return (
    <Card>
      <CardHeader
        title="Alert routing"
        description="Which channels receive each event. Without a rule, every enabled channel on the account is used."
      />
      <CardBody className="space-y-5">
        {error ? <ErrorNote message={error} /> : null}
        {channels.length === 0 && !channelsLoading ? (
          <p className="text-xs text-[var(--color-ink-muted)]">
            This account has no channels yet — add one on the Alerts page.
          </p>
        ) : null}

        {EVENTS.map((event) => {
          const route = detail.routing[event.key];
          const mode = modes[event.key];
          return (
            <div key={event.key} className="space-y-2 border-b border-[var(--color-border)] pb-4 last:border-0 last:pb-0">
              <Field label={event.label} htmlFor={`routing-${event.key}`} hint={event.description}>
                <Select
                  id={`routing-${event.key}`}
                  value={mode}
                  onChange={(changeEvent) =>
                    setModes((current) => ({ ...current, [event.key]: changeEvent.target.value as Mode }))
                  }
                >
                  <option value="inherit">Account default (all enabled channels)</option>
                  <option value="custom">Only the channels I choose</option>
                  <option value="suppress">Suppress this event</option>
                  {mode === "invalid" ? (
                    // A stored value the API did not write. Choosing any of the
                    // rules above replaces it; nothing is sent in the meantime.
                    <option value="invalid">Stored rule is invalid — choose a rule</option>
                  ) : null}
                </Select>
              </Field>

              {mode === "custom" ? (
                <div className="grid gap-1.5 sm:grid-cols-2">
                  {channels.map((channel) => (
                    <label
                      key={channel.id}
                      className={cn(
                        "flex items-center gap-2 rounded-lg border border-[var(--color-border)] px-3 py-1.5 text-xs",
                        channel.enabled ? "" : "opacity-60",
                      )}
                    >
                      <input
                        type="checkbox"
                        checked={selected[event.key].includes(channel.id)}
                        onChange={() => toggle(event.key, channel.id)}
                        className="accent-[var(--color-accent)]"
                      />
                      <span className="truncate">{channel.name}</span>
                      <span className="text-[10px] text-[var(--color-ink-subtle)]">{channel.type}</span>
                      {!channel.enabled ? (
                        <span className="ml-auto text-[10px] text-[var(--color-ink-subtle)]">disabled</span>
                      ) : null}
                    </label>
                  ))}
                </div>
              ) : null}

              <Effective route={route} />
            </div>
          );
        })}

        <div className="flex items-center justify-between gap-3">
          <p className="text-[11px] text-[var(--color-ink-subtle)]">
            A rule&apos;s channels are never swapped for the account default; if they are all unavailable, nothing is sent.
          </p>
          <Button variant="primary" size="sm" onClick={save} loading={saving} disabled={!dirty || !canSave}>
            Save routing
          </Button>
        </div>
      </CardBody>
    </Card>
  );
}

function Effective({ route }: { route: EffectiveRoute }) {
  const source = route.source === "account_default" ? "Account default" : "Monitor rule";
  const icon =
    route.suppressed ? (
      <BellOff className="h-3 w-3" aria-hidden />
    ) : (
      <Radio className="h-3 w-3" aria-hidden />
    );

  let detail: string;
  if (route.suppressed) {
    detail = "Nothing is sent for this event.";
  } else if (route.mode === "invalid") {
    detail = "The stored rule is invalid; nothing is sent until it is fixed.";
  } else if (route.effective_channels.length === 0) {
    detail = "No available channels — nothing will be sent.";
  } else {
    detail = route.effective_channels.map((channel) => channel.name).join(", ");
  }

  const skipped = route.skipped.filter((channel) => channel.reason);

  return (
    <div className="flex flex-wrap items-center gap-2 text-[11px] text-[var(--color-ink-muted)]">
      <span className="flex items-center gap-1.5 text-[var(--color-ink-subtle)]">{icon}Effective:</span>
      <StatusBadge status={route.status === "active" ? "operational" : route.status === "invalid" ? "down" : "degraded"} />
      <span>
        {source} — {detail}
      </span>
      {skipped.length > 0 ? (
        <span className="text-[var(--color-ink-subtle)]">
          (skipped:{" "}
          {skipped
            .map((channel) => `${channel.name ?? `channel ${channel.id}`} · ${channel.reason}`)
            .join(", ")}
          )
        </span>
      ) : null}
    </div>
  );
}
