import { useCallback, useEffect, useId, useMemo, useRef, useState, type FormEvent } from "react";
import { Icon } from "./icons";
import { useShell } from "./shellctx";
import {
  CHECK_INTERVAL_OPTIONS,
  CONDITION_LABELS,
  DURATION_OPTIONS,
  WATCH_SYNC_EVENT,
  conditionsForTarget,
  createWatchRecord,
  evaluateQuietHours,
  formatWatchTime,
  isValidClock,
  normalizeOwner,
  pruneStore,
  readWatchStore,
  reconcileStore,
  summarizeCoverage,
  targetOptionsOf,
  watchStorageKey,
  writeWatchStore,
  type QuietHoursConfig,
  type TargetOption,
  type WatchAlert,
  type WatchCondition,
  type WatchRecord,
  type WatchStore,
} from "./watchModel";
import "./workWatches.css";

function targetKey(t: TargetOption): string {
  return `${t.kind}:${t.id}`;
}

function freshnessLabel(freshness: string): string {
  switch (freshness) {
    case "current":
      return "Current";
    case "stale":
      return "Stale";
    case "partial":
      return "Partial";
    case "degraded":
      return "Degraded";
    case "offline":
      return "Offline";
    case "off":
      return "Not connected";
    default:
      return "Unknown";
  }
}

export function WorkWatches() {
  const { owner, state, live, go } = useShell();
  const normalizedOwner = normalizeOwner(owner);
  const storageKey = watchStorageKey(normalizedOwner);
  const panelId = useId();
  const originId = useId();
  const [open, setOpen] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const nowRef = useRef(nowMs);
  nowRef.current = nowMs;
  const [storageWarning, setStorageWarning] = useState("");
  const [formNotice, setFormNotice] = useState("");
  const storageOkRef = useRef(true);

  const [store, setStore] = useState<WatchStore>(() => {
    const initial = readWatchStore(normalizedOwner);
    storageOkRef.current = initial.storageAvailable;
    return initial.store;
  });
  const storeRef = useRef(store);
  storeRef.current = store;

  const targetOptions = useMemo(() => targetOptionsOf(state), [state]);
  const [selectedTargetKey, setSelectedTargetKey] = useState<string>("workday:workday");
  const selectedTarget = useMemo(
    () => targetOptions.find((t) => targetKey(t) === selectedTargetKey) ?? targetOptions[0],
    [targetOptions, selectedTargetKey]
  );

  const validConditions = useMemo(
    () => conditionsForTarget(selectedTarget.kind),
    [selectedTarget.kind]
  );
  const [condition, setCondition] = useState<WatchCondition>("needs_decision");
  const [durationMs, setDurationMs] = useState<number>(DURATION_OPTIONS[2].ms);
  const [checkIntervalMs, setCheckIntervalMs] = useState<number>(CHECK_INTERVAL_OPTIONS[1].ms);

  useEffect(() => {
    if (!validConditions.includes(condition)) {
      setCondition(validConditions[0]);
    }
  }, [validConditions, condition]);

  const commitStore = useCallback(
    (updater: (current: WatchStore) => { store: WatchStore; changed: boolean }): boolean => {
      if (!normalizedOwner) return false;
      const latest = storageOkRef.current
        ? readWatchStore(normalizedOwner)
        : { store: storeRef.current, storageAvailable: false };
      storageOkRef.current = latest.storageAvailable;
      const base = latest.storageAvailable ? latest.store : storeRef.current;
      const result = updater(base);
      if (!result.changed) {
        if (latest.storageAvailable && JSON.stringify(latest.store) !== JSON.stringify(storeRef.current)) {
          storeRef.current = latest.store;
          setStore(latest.store);
        }
        return false;
      }
      const pruned = pruneStore(result.store);
      storeRef.current = pruned;
      setStore(pruned);
      const saved = writeWatchStore(pruned, originId);
      storageOkRef.current = saved;
      setStorageWarning(saved ? "" : "Browser storage is unavailable; watches stay in this tab only.");
      return true;
    },
    [normalizedOwner, originId]
  );

  useEffect(() => {
    const loaded = readWatchStore(normalizedOwner);
    storageOkRef.current = loaded.storageAvailable;
    setStorageWarning(loaded.storageAvailable ? "" : "Browser storage is unavailable; watches stay in this tab only.");
    storeRef.current = loaded.store;
    setStore(loaded.store);
  }, [normalizedOwner]);

  useEffect(() => {
    if (!storageKey) return;
    const syncFromStorage = () => {
      const loaded = readWatchStore(normalizedOwner);
      storageOkRef.current = loaded.storageAvailable;
      if (loaded.storageAvailable) {
        storeRef.current = loaded.store;
        setStore(loaded.store);
      }
    };
    const onStorage = (e: StorageEvent) => {
      if (e.key === null || e.key === storageKey) {
        syncFromStorage();
      }
    };
    const onLocalSync = (e: Event) => {
      const detail = (e as CustomEvent<{ key?: string; origin?: string }>).detail;
      if (detail?.origin === originId) return;
      if (!detail?.key || detail.key === storageKey) {
        syncFromStorage();
      }
    };
    window.addEventListener("storage", onStorage);
    window.addEventListener(WATCH_SYNC_EVENT, onLocalSync);
    return () => {
      window.removeEventListener("storage", onStorage);
      window.removeEventListener(WATCH_SYNC_EVENT, onLocalSync);
    };
  }, [normalizedOwner, storageKey, originId]);

  useEffect(() => {
    if (!normalizedOwner) return;
    const tickNow = Date.now();
    setNowMs(tickNow);
    commitStore((current) => reconcileStore(current, state, live, tickNow));
  }, [normalizedOwner, state, live, commitStore]);

  const day = state?.workday;
  const zone = day?.zone;
  const coverage = useMemo(() => summarizeCoverage(state, live), [state, live]);
  const quiet = useMemo(() => evaluateQuietHours(store.quietHours, day, nowMs), [store.quietHours, day, nowMs]);

  const needsTicker = useMemo(
    () =>
      store.watches.some((w) => w.status === "active") ||
      store.alerts.some((a) => a.acknowledgedAt === null && (a.heldByQuietHours || quiet.active)),
    [store.watches, store.alerts, quiet.active]
  );

  useEffect(() => {
    if (!needsTicker || !normalizedOwner) return;
    const timer = window.setInterval(() => {
      const tickNow = Date.now();
      const prevQuiet = evaluateQuietHours(storeRef.current.quietHours, state?.workday, nowRef.current).active;
      const nextQuiet = evaluateQuietHours(storeRef.current.quietHours, state?.workday, tickNow).active;
      const changed = commitStore((current) => reconcileStore(current, state, live, tickNow));
      if (changed || prevQuiet !== nextQuiet) {
        nowRef.current = tickNow;
        setNowMs(tickNow);
      }
    }, 15_000);
    return () => window.clearInterval(timer);
  }, [needsTicker, normalizedOwner, state, live, commitStore]);

  const activeWatches = useMemo(() => store.watches.filter((w) => w.status === "active"), [store.watches]);
  const visibleAlerts = useMemo(
    () => store.alerts.filter((a) => a.acknowledgedAt === null && !a.heldByQuietHours && !quiet.active),
    [store.alerts, quiet.active]
  );
  const heldAlerts = useMemo(
    () => store.alerts.filter((a) => a.acknowledgedAt === null && (a.heldByQuietHours || quiet.active)),
    [store.alerts, quiet.active]
  );

  function openTarget(kind: WatchRecord["targetKind"], id: string) {
    if (kind === "task") {
      go({ kind: "task", id });
    } else if (kind === "source") {
      go({ kind: "desk", section: "health" });
    } else {
      go({ kind: "desk", section: "brief" });
    }
  }

  function handleAddWatch(e: FormEvent) {
    e.preventDefault();
    setFormNotice("");
    if (!normalizedOwner) {
      setFormNotice("Owner identity is required before creating a watch.");
      return;
    }
    const tickNow = Date.now();
    setNowMs(tickNow);
    let duplicate = false;
    commitStore((current) => {
      const reconciled = reconcileStore(current, state, live, tickNow).store;
      const exists = reconciled.watches.some(
        (w) =>
          w.status === "active" &&
          w.targetKind === selectedTarget.kind &&
          w.targetId === selectedTarget.id &&
          w.condition === condition
      );
      if (exists) {
        duplicate = true;
        return { store: reconciled, changed: false };
      }
      const nextWatch = createWatchRecord({
        owner: normalizedOwner,
        target: selectedTarget,
        condition,
        durationMs,
        checkIntervalMs,
        state,
        nowMs: tickNow,
      });
      const withWatch: WatchStore = {
        ...reconciled,
        watches: [nextWatch, ...reconciled.watches],
      };
      const evaluated = reconcileStore(withWatch, state, live, tickNow);
      return { store: evaluated.store, changed: true };
    });
    if (duplicate) {
      setFormNotice("An active watch already covers that target and condition.");
    }
  }

  function handleStopWatch(id: string) {
    const tickNow = Date.now();
    setNowMs(tickNow);
    commitStore((current) => {
      let found = false;
      const watches = current.watches.map((w) => {
        if (w.id !== id || w.status !== "active") return w;
        found = true;
        return { ...w, status: "stopped" as const, nextCheckAt: null, stoppedAt: tickNow };
      });
      return { store: { ...current, watches }, changed: found };
    });
  }

  function handleRemoveWatch(id: string) {
    commitStore((current) => {
      const watches = current.watches.filter((w) => w.id !== id);
      if (watches.length === current.watches.length) return { store: current, changed: false };
      const alerts = current.alerts.filter((a) => a.watchId !== id);
      const seen: Record<string, number> = {};
      for (const [k, v] of Object.entries(current.seen)) {
        if (!k.startsWith(`${id}::`)) seen[k] = v;
      }
      return { store: { ...current, watches, alerts, seen }, changed: true };
    });
  }

  function handleDismissAlert(alertId: string) {
    const tickNow = Date.now();
    commitStore((current) => {
      let updated = false;
      const alerts = current.alerts.map((a) => {
        if (a.id !== alertId || a.acknowledgedAt !== null) return a;
        updated = true;
        return { ...a, acknowledgedAt: tickNow };
      });
      return { store: { ...current, alerts }, changed: updated };
    });
  }

  function updateQuietHours(patch: Partial<QuietHoursConfig>) {
    const tickNow = Date.now();
    setNowMs(tickNow);
    commitStore((current) => {
      const nextQuiet: QuietHoursConfig = {
        enabled: patch.enabled ?? current.quietHours.enabled,
        start: patch.start && isValidClock(patch.start) ? patch.start : current.quietHours.start,
        end: patch.end && isValidClock(patch.end) ? patch.end : current.quietHours.end,
      };
      const updated: WatchStore = { ...current, quietHours: nextQuiet };
      const evaluated = reconcileStore(updated, state, live, tickNow);
      return { store: evaluated.store, changed: true };
    });
  }

  function renderAlertRow(alert: WatchAlert, held: boolean) {
    return (
      <div
        key={alert.id}
        className={`ww-alert ${held ? "held" : ""}`}
        role={held ? "status" : "alert"}
      >
        <div className="ww-alert-main">
          <div className="ww-alert-summary">{alert.summary}</div>
          <div className="ww-alert-meta">
            {alert.source} · {freshnessLabel(alert.freshness)}
            {alert.observedAt ? ` · observed ${formatWatchTime(alert.observedAt, zone)}` : " · observation time unavailable"}
            {held ? " · held by quiet hours" : ""}
          </div>
        </div>
        <div className="ww-alert-ops">
          <button
            type="button"
            className="ww-btn"
            onClick={() => openTarget(alert.targetKind, alert.targetId)}
          >
            {alert.targetKind === "task" ? `Open ${alert.targetId}` : "Open Desk"}
          </button>
          <button
            type="button"
            className="ww-btn"
            aria-label={`Dismiss alert for ${alert.targetLabel}`}
            onClick={() => handleDismissAlert(alert.id)}
          >
            Dismiss
          </button>
        </div>
      </div>
    );
  }

  const quietWindowInvalid =
    store.quietHours.enabled && store.quietHours.start === store.quietHours.end;

  return (
    <section className="col ww-wrap" aria-label="Work watches">
      <div className="ww-bar">
        <button
          type="button"
          className="ww-toggle"
          aria-expanded={open}
          aria-controls={panelId}
          onClick={() => setOpen((v) => !v)}
        >
          <Icon name="chev" size={11} className="ww-chev" />
          <span className="ww-title">Watches</span>
          <span className="ww-meta-inline">
            <span>{activeWatches.length} active</span>
            {visibleAlerts.length > 0 && (
              <span className="ww-pill attn">
                {visibleAlerts.length} alert{visibleAlerts.length === 1 ? "" : "s"}
              </span>
            )}
            {quiet.active && (
              <span className="ww-pill work">
                Quiet{heldAlerts.length > 0 ? ` · ${heldAlerts.length} held` : ""}
              </span>
            )}
            {!live ? (
              <span className="ww-pill muted">Offline</span>
            ) : coverage.degraded.length > 0 ? (
              <span className="ww-pill attn">
                {coverage.degraded.length} source{coverage.degraded.length === 1 ? "" : "s"} {coverage.freshness}
              </span>
            ) : !day ? (
              <span className="ww-pill muted">Coverage unknown</span>
            ) : null}
          </span>
        </button>
      </div>

      {visibleAlerts.length > 0 && (
        <div className="ww-alerts" aria-label="Active watch alerts">
          {visibleAlerts.map((a) => renderAlertRow(a, false))}
        </div>
      )}

      {open && (
        <div id={panelId} className="ww-body">
          {storageWarning && (
            <p className="ww-note warn" role="status">
              {storageWarning}
            </p>
          )}

          <div className="ww-section">
            <div className="ww-section-head">
              <span className="ww-eyebrow">
                Owner · {normalizedOwner || "Unavailable"} · {live ? "Live" : "Offline"}
              </span>
              <span className="ww-eyebrow">Freshness · {freshnessLabel(coverage.freshness)}</span>
            </div>
            {coverage.sources.length > 0 && (
              <div className="ww-sources" aria-label="Workday source freshness">
                {coverage.sources.map((s) => (
                  <span
                    key={s.source}
                    className={`ww-source-item ${
                      s.freshness === "off" ? "off" : s.freshness !== "current" ? "bad" : ""
                    }`}
                  >
                    {s.source}: {s.state}
                    {s.at ? ` (${formatWatchTime(s.at, zone)})` : " (time unavailable)"}
                  </span>
                ))}
              </div>
            )}
            {coverage.disclosures.map((line) => (
              <p key={line} className="ww-note warn">
                {line}
              </p>
            ))}
          </div>

          <div className="ww-section">
            <div className="ww-quiet-row">
              <label className="ww-check">
                <input
                  type="checkbox"
                  checked={store.quietHours.enabled}
                  onChange={(e) => updateQuietHours({ enabled: e.target.checked })}
                />
                <span>Quiet hours</span>
              </label>
              <div className="ww-time-pair">
                <label>
                  <span>From</span>
                  <input
                    type="time"
                    aria-label="Quiet hours start"
                    value={store.quietHours.start}
                    onChange={(e) => updateQuietHours({ start: e.target.value })}
                  />
                </label>
                <label>
                  <span>To</span>
                  <input
                    type="time"
                    aria-label="Quiet hours end"
                    value={store.quietHours.end}
                    onChange={(e) => updateQuietHours({ end: e.target.value })}
                  />
                </label>
              </div>
              {quiet.active && (
                <span className="ww-note mono-note">
                  Active: {quiet.reason}
                  {quiet.untilMs ? ` · until ${formatWatchTime(quiet.untilMs, zone)}` : ""}
                </span>
              )}
              {quietWindowInvalid && (
                <span className="ww-note warn">Start and end times match; quiet hours are inactive.</span>
              )}
            </div>
          </div>

          <div className="ww-section">
            <span className="ww-eyebrow">New expiring watch</span>
            <form className="ww-form" onSubmit={handleAddWatch}>
              <label className="ww-field">
                <span>Target</span>
                <select
                  aria-label="Watch target"
                  value={targetKey(selectedTarget)}
                  onChange={(e) => {
                    setSelectedTargetKey(e.target.value);
                    setFormNotice("");
                  }}
                >
                  {targetOptions.map((opt) => (
                    <option key={targetKey(opt)} value={targetKey(opt)}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </label>

              <label className="ww-field">
                <span>Condition</span>
                <select
                  aria-label="Watch condition"
                  value={condition}
                  onChange={(e) => {
                    setCondition(e.target.value as WatchCondition);
                    setFormNotice("");
                  }}
                >
                  {validConditions.map((c) => (
                    <option key={c} value={c}>
                      {CONDITION_LABELS[c]}
                    </option>
                  ))}
                </select>
              </label>

              <label className="ww-field compact">
                <span>Expires in</span>
                <select
                  aria-label="Watch duration"
                  value={durationMs}
                  onChange={(e) => setDurationMs(Number(e.target.value))}
                >
                  {DURATION_OPTIONS.map((opt) => (
                    <option key={opt.ms} value={opt.ms}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </label>

              <label className="ww-field compact">
                <span>Check every</span>
                <select
                  aria-label="Check interval"
                  value={checkIntervalMs}
                  onChange={(e) => setCheckIntervalMs(Number(e.target.value))}
                >
                  {CHECK_INTERVAL_OPTIONS.map((opt) => (
                    <option key={opt.ms} value={opt.ms}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </label>

              <button type="submit" className="ww-btn pri" disabled={!normalizedOwner}>
                Start watch
              </button>
            </form>
            {formNotice && (
              <p className="ww-note warn" role="status">
                {formNotice}
              </p>
            )}
          </div>

          <div className="ww-section">
            <span className="ww-eyebrow">Configured watches ({store.watches.length})</span>
            {store.watches.length === 0 ? (
              <p className="ww-note">No watches set. Add a time-bounded watch above to follow a task, source, or workday condition.</p>
            ) : (
              <ul className="ww-list" aria-label="Watches list">
                {store.watches.map((w) => {
                  const sourceMeta =
                    w.targetKind === "source"
                      ? coverage.sources.find((s) => s.source === w.targetId)
                      : undefined;
                  const watchFreshness = !live
                    ? "offline"
                    : sourceMeta
                      ? sourceMeta.freshness
                      : coverage.freshness;
                  return (
                    <li key={w.id} className="ww-row">
                      <div className="ww-row-main">
                        <div className="ww-row-title">
                          <span className={`ww-pill ${w.status === "active" ? "work" : "muted"}`}>
                            {w.status}
                          </span>
                          <button
                            type="button"
                            className="ww-link"
                            onClick={() => openTarget(w.targetKind, w.targetId)}
                          >
                            {w.targetLabel}
                          </button>
                          <span className="ww-row-cond">· {CONDITION_LABELS[w.condition]}</span>
                        </div>
                        <div className="ww-row-meta">
                          Owner {w.owner}
                          {" · "}
                          {w.status === "active"
                            ? live
                              ? `Next check ${formatWatchTime(w.nextCheckAt, zone)}`
                              : "Next check on reconnect"
                            : w.status === "stopped"
                              ? `Stopped ${formatWatchTime(w.stoppedAt, zone)}`
                              : "Expired"}
                          {" · "}
                          Ends {formatWatchTime(w.expiresAt, zone)}
                          {" · "}
                          Source Workday ({freshnessLabel(watchFreshness)})
                        </div>
                      </div>
                      <div className="ww-row-ops">
                        {w.status === "active" ? (
                          <button
                            type="button"
                            className="ww-btn stop"
                            aria-label={`Stop watch for ${w.targetLabel}`}
                            onClick={() => handleStopWatch(w.id)}
                          >
                            <Icon name="stop" size={11} />
                            <span>Stop</span>
                          </button>
                        ) : (
                          <button
                            type="button"
                            className="ww-btn"
                            aria-label={`Remove watch for ${w.targetLabel}`}
                            onClick={() => handleRemoveWatch(w.id)}
                          >
                            Remove
                          </button>
                        )}
                      </div>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>

          {heldAlerts.length > 0 && (
            <div className="ww-section">
              <span className="ww-eyebrow">Held during quiet hours ({heldAlerts.length})</span>
              <div className="ww-alerts">{heldAlerts.map((a) => renderAlertRow(a, true))}</div>
            </div>
          )}

          <p className="ww-footer">
            Checks work updates while this tab is open. Saved in this browser only.
          </p>
        </div>
      )}
    </section>
  );
}
