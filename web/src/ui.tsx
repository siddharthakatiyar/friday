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
/** `option`: one checkbox in the dialog (e.g. "Skip testing"); `onChange` hears every change, so the caller reads it once the step says yes. */
export interface ConfirmOption { label: string; hint?: string; initial?: boolean; onChange: (checked: boolean) => void }
export interface ConfirmSpec { title: string; body?: string; ok?: string; danger?: boolean; option?: ConfirmOption }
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
        const buttons = [...(boxRef.current?.querySelectorAll<HTMLElement>("button, input") ?? [])];
        if (!buttons.length) return;
        const i = buttons.indexOf(document.activeElement as HTMLElement);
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
        {spec.option && (
          <label className="copt">
            <input type="checkbox" defaultChecked={!!spec.option.initial} onChange={(e) => spec.option!.onChange(e.currentTarget.checked)} />
            <span><b>{spec.option.label}</b>{spec.option.hint && <small>{spec.option.hint}</small>}</span>
          </label>
        )}
        <div className="cacts">
          <button type="button" ref={cancelRef} className="btn" onClick={() => onDone(false)}>Cancel</button>
          <button type="button" ref={okRef} className={`btn ${spec.danger ? "danger solid" : "pri"}`}
            onClick={(e) => { if (e.detail <= 1 && armed()) onDone(true); }}>{spec.ok ?? "OK"}</button>
        </div>
      </div>
    </div>
  );
}

/** What an in-app prompt asks: a question, one field, and the button that submits it. `check` returns why the value can't be used ("" when
 * it can); the dialog stays open and shows it. `multiline`: a text area (⌘/Ctrl+Enter submits). `optional`: an empty answer is "" (null is
 * still Cancel). */
export interface PromptSpec {
  title: string; body?: string; label: string; placeholder?: string; initial?: string; ok?: string; check?: (value: string) => string;
  multiline?: boolean; optional?: boolean;
}
export type Prompt = (spec: PromptSpec) => Promise<string | null>;
export const PromptCtx = createContext<Prompt>(async () => null);
export const usePrompt = (): Prompt => useContext(PromptCtx);

/** The in-app prompt (instead of the browser's prompt()): Enter or the action button submits the trimmed value; Escape, Cancel or the
 * backdrop answers null. Keys are kept from the page's shortcuts like the confirm dialog's. */
export function PromptDialog({ spec, onDone }: { spec: PromptSpec; onDone: (value: string | null) => void }) {
  const [value, setValue] = useState(spec.initial ?? "");
  const [err, setErr] = useState("");
  const input = useRef<HTMLInputElement & HTMLTextAreaElement>(null);
  const boxRef = useRef<HTMLFormElement>(null);
  const opened = useRef(Date.now());
  const armed = () => Date.now() - opened.current >= ARM_MS;
  useEffect(() => {
    const back = document.activeElement as HTMLElement | null;
    input.current?.focus();
    input.current?.select();
    const key = (e: KeyboardEvent) => {
      e.stopPropagation();
      if (e.key === "Escape") { e.preventDefault(); onDone(null); return; }
      if (e.key === "Enter" && (e.repeat || !armed())) { e.preventDefault(); return; }
      if (e.key === "Enter" && spec.multiline && (e.metaKey || e.ctrlKey)) { e.preventDefault(); boxRef.current?.requestSubmit(); return; }
      if (e.key === "Tab") {
        const items = [...(boxRef.current?.querySelectorAll<HTMLElement>("input, textarea, button") ?? [])];
        if (!items.length) return;
        const i = items.indexOf(document.activeElement as HTMLElement);
        e.preventDefault();
        items[(i + (e.shiftKey ? -1 : 1) + items.length) % items.length].focus();
      }
    };
    window.addEventListener("keydown", key, true);
    return () => { window.removeEventListener("keydown", key, true); if (back?.isConnected) back.focus(); };
  }, [onDone, spec]);
  const submit = () => {
    const v = value.trim();
    const why = v ? (spec.check?.(v) ?? "") : spec.optional ? "" : "Enter a value first.";
    if (why) { setErr(why); input.current?.focus(); return; }
    onDone(v);
  };
  return (
    <div className="cwrap" onMouseDown={(e) => { if (e.target === e.currentTarget && armed()) onDone(null); }}>
      <form className="cdialog" ref={boxRef} role="dialog" aria-modal="true" aria-labelledby="prompt-t" aria-describedby={spec.body ? "prompt-b" : undefined}
        noValidate onSubmit={(e) => { e.preventDefault(); if (armed()) submit(); }}>
        <h2 id="prompt-t">{spec.title}</h2>
        {spec.body && <p id="prompt-b">{spec.body}</p>}
        <label className="cfield">
          <span>{spec.label}</span>
          {spec.multiline
            ? <textarea ref={input} className="in" rows={4} value={value} placeholder={spec.placeholder} autoComplete="off"
                aria-invalid={err ? true : undefined} onChange={(e) => { setValue(e.target.value); setErr(""); }} />
            : <input ref={input} className="in mono" value={value} placeholder={spec.placeholder} spellCheck={false} autoComplete="off"
                aria-invalid={err ? true : undefined} onChange={(e) => { setValue(e.target.value); setErr(""); }} />}
        </label>
        {err && <p className="cerr" role="alert">{err}</p>}
        <div className="cacts">
          <button type="button" className="btn" onClick={() => onDone(null)}>Cancel</button>
          <button type="submit" className="btn pri">{spec.ok ?? "OK"}</button>
        </div>
      </form>
    </div>
  );
}

type Open = { id: number; kind: "confirm"; spec: ConfirmSpec } | { id: number; kind: "prompt"; spec: PromptSpec };

/** Provides useConfirm() and usePrompt() to everything under it and draws one dialog at a time. A new ask, a route change (the step was
 * about the page you left) or unmounting answers the open one with "no" (false, or null for a prompt), so no caller is left waiting. */
export function ConfirmHost({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState<Open | null>(null);
  const pending = useRef<((answer: boolean | string | null) => void) | null>(null);
  const seq = useRef(0);
  // "no" for whichever kind is open: a confirm resolves false, a prompt null
  const settle = useCallback((answer: boolean | string | null) => { const r = pending.current; pending.current = null; r?.(answer); }, []);
  const confirm = useCallback<Confirm>((spec) => new Promise<boolean>((resolve) => {
    settle(null);
    pending.current = (a) => resolve(a === true);
    setOpen({ id: ++seq.current, kind: "confirm", spec });
  }), [settle]);
  const prompt = useCallback<Prompt>((spec) => new Promise<string | null>((resolve) => {
    settle(null);
    pending.current = (a) => resolve(typeof a === "string" ? a : null);
    setOpen({ id: ++seq.current, kind: "prompt", spec });
  }), [settle]);
  const done = useCallback((answer: boolean | string | null) => { settle(answer); setOpen(null); }, [settle]);
  useEffect(() => {
    const away = () => done(null);
    window.addEventListener("hashchange", away);
    return () => { window.removeEventListener("hashchange", away); settle(null); };
  }, [done, settle]);
  return (
    <ConfirmCtx.Provider value={confirm}>
      <PromptCtx.Provider value={prompt}>
        {children}
        {open?.kind === "confirm" && <ConfirmDialog key={open.id} spec={open.spec} onDone={done} />}
        {open?.kind === "prompt" && <PromptDialog key={open.id} spec={open.spec} onDone={done} />}
      </PromptCtx.Provider>
    </ConfirmCtx.Provider>
  );
}
