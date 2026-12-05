import { createContext, useContext, type ReactNode } from "react";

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
