import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";

export type Notify = (text: string, kind?: "info" | "error") => void;
export const NotifyCtx = createContext<Notify>(() => undefined);
export const useNotify = (): Notify => useContext(NotifyCtx);

export function Toasts({ items }: { items: { id: number; text: string; kind: string }[] }) {
  return (
    <div className="toasts" role="status" aria-live="polite">
      {items.map((t) => <div key={t.id} className={`toast ${t.kind}`}>{t.text}</div>)}
    </div>
  );
}

export const LiveDot = ({ title = "running" }: { title?: string }) => <span className="live-dot" title={title} aria-label={title} />;

export function Pill({ children, tone = "" }: { children: ReactNode; tone?: string }) {
  return <span className={`pill ${tone}`}>{children}</span>;
}

export const errText = (e: unknown): string => (e instanceof Error ? e.message : String(e));

/** What a confirm step asks: a question, what will happen, and the button that does it. A danger step focuses Cancel. */
export interface ConfirmSpec { title: string; body?: string; ok?: string; danger?: boolean }
export type Confirm = (spec: ConfirmSpec) => Promise<boolean>;
export const ConfirmCtx = createContext<Confirm>(async () => false);
export const useConfirm = (): Confirm => useContext(ConfirmCtx);

/** Clicks and held keys this soon after the dialog opens are the tail of whatever opened it (a double-click, a held Enter). */
const ARM_MS = 300;

/** The in-app confirm dialog: the action button says yes; Escape, Cancel or the backdrop says no. */
export function ConfirmDialog({ spec, onDone }: { spec: ConfirmSpec; onDone: (ok: boolean) => void }) {
  const okRef = useRef<HTMLButtonElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  const opened = useRef(Date.now());
  const armed = () => Date.now() - opened.current >= ARM_MS;
  useEffect(() => {
    const back = document.activeElement as HTMLElement | null;   // read before moving focus, so it's returned there on close
    (spec.danger ? cancelRef : okRef).current?.focus();
    // capture phase: the page's own shortcuts (N, T, /, ⌘K, Escape) never see a key while the dialog is open; Enter and Space still
    // press the focused button (that's the browser's default action, which stopPropagation leaves alone) and Tab stays inside.
    const key = (e: KeyboardEvent) => {
      e.stopPropagation();
      if (e.key === "Escape") { e.preventDefault(); onDone(false); return; }
      if ((e.key === "Enter" || e.key === " ") && (e.repeat || !armed())) { e.preventDefault(); return; }
      if (e.key === "Tab") {
        const buttons = [...(boxRef.current?.querySelectorAll<HTMLButtonElement>("button") ?? [])];
        if (!buttons.length) return;
        const i = buttons.indexOf(document.activeElement as HTMLButtonElement);
        e.preventDefault();
        buttons[(i + (e.shiftKey ? -1 : 1) + buttons.length) % buttons.length].focus();
      }
    };
    window.addEventListener("keydown", key, true);
    return () => { window.removeEventListener("keydown", key, true); if (back?.isConnected) back.focus(); };
  }, [onDone, spec]);
  return (
    <div className="cwrap" onMouseDown={(e) => { if (e.target === e.currentTarget && armed()) onDone(false); }}>
      <div className="cdialog" ref={boxRef} role="alertdialog" aria-modal="true" aria-labelledby="confirm-t" aria-describedby={spec.body ? "confirm-b" : undefined}>
        <h2 id="confirm-t">{spec.title}</h2>
        {spec.body && <p id="confirm-b">{spec.body}</p>}
        <div className="cacts">
          <button type="button" ref={cancelRef} className="btn" onClick={() => onDone(false)}>Cancel</button>
          <button type="button" ref={okRef} className={`btn ${spec.danger ? "danger solid" : "pri"}`}
            onClick={(e) => { if (e.detail <= 1 && armed()) onDone(true); }}>{spec.ok ?? "OK"}</button>
        </div>
      </div>
    </div>
  );
}

/** Provides useConfirm() to everything under it and draws one dialog at a time. A new ask, a route change (the step was about the
 * page you left) or unmounting answers the open one with "no", so no caller is left waiting. */
export function ConfirmHost({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState<{ id: number; spec: ConfirmSpec } | null>(null);
  const pending = useRef<((ok: boolean) => void) | null>(null);
  const seq = useRef(0);
  const settle = useCallback((ok: boolean) => { const r = pending.current; pending.current = null; r?.(ok); }, []);
  const confirm = useCallback<Confirm>((spec) => new Promise<boolean>((resolve) => {
    settle(false);
    pending.current = resolve;
    setOpen({ id: ++seq.current, spec });
  }), [settle]);
  const done = useCallback((ok: boolean) => { settle(ok); setOpen(null); }, [settle]);
  useEffect(() => {
    const away = () => done(false);
    window.addEventListener("hashchange", away);
    return () => { window.removeEventListener("hashchange", away); settle(false); };
  }, [done, settle]);
  return (
    <ConfirmCtx.Provider value={confirm}>
      {children}
      {open && <ConfirmDialog key={open.id} spec={open.spec} onDone={done} />}
    </ConfirmCtx.Provider>
  );
}
