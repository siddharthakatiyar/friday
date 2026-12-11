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

/** What a confirm step asks: a question, what will happen, and the button that does it. */
export interface ConfirmSpec { title: string; body?: string; ok?: string; danger?: boolean }
export type Confirm = (spec: ConfirmSpec) => Promise<boolean>;
export const ConfirmCtx = createContext<Confirm>(async () => false);
export const useConfirm = (): Confirm => useContext(ConfirmCtx);

/** The in-app confirm dialog: Enter or the action button says yes; Escape, Cancel or the backdrop says no. */
export function ConfirmDialog({ spec, onDone }: { spec: ConfirmSpec; onDone: (ok: boolean) => void }) {
  const okRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    okRef.current?.focus();
    const key = (e: KeyboardEvent) => { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); onDone(false); } };
    window.addEventListener("keydown", key, true);
    return () => window.removeEventListener("keydown", key, true);
  }, [onDone]);
  return (
    <div className="cwrap" onMouseDown={(e) => { if (e.target === e.currentTarget) onDone(false); }}>
      <div className="confirm" role="alertdialog" aria-modal="true" aria-labelledby="confirm-t" aria-describedby={spec.body ? "confirm-b" : undefined}>
        <h2 id="confirm-t">{spec.title}</h2>
        {spec.body && <p id="confirm-b">{spec.body}</p>}
        <div className="cacts">
          <button type="button" className="btn" onClick={() => onDone(false)}>Cancel</button>
          <button type="button" ref={okRef} className={`btn ${spec.danger ? "danger solid" : "pri"}`} onClick={() => onDone(true)}>{spec.ok ?? "OK"}</button>
        </div>
      </div>
    </div>
  );
}

/** Provides useConfirm() to everything under it and draws one dialog at a time. */
export function ConfirmHost({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState<{ spec: ConfirmSpec; resolve: (ok: boolean) => void } | null>(null);
  const confirm = useCallback<Confirm>((spec) => new Promise<boolean>((resolve) => {
    setOpen((prev) => { prev?.resolve(false); return { spec, resolve }; });
  }), []);
  const done = useCallback((ok: boolean) => setOpen((cur) => { cur?.resolve(ok); return null; }), []);
  return (
    <ConfirmCtx.Provider value={confirm}>
      {children}
      {open && <ConfirmDialog spec={open.spec} onDone={done} />}
    </ConfirmCtx.Provider>
  );
}
