import { useState } from "react";
import { api, ApiError } from "./api";
import { setToken } from "./session";

export const ticketFrom = (s: string): string => {
  const m = /[#&?]t=([\w.-]+)/.exec(s);
  return m ? m[1] : /^[0-9a-f]{32}\.\d+\.[0-9a-f]{64}$/.test(s.trim()) ? s.trim() : "";
};

export function Login({ onDone, initialError }: { onDone: () => void; initialError?: string }) {
  const [value, setValue] = useState("");
  const [error, setError] = useState(initialError ?? "");
  const [busy, setBusy] = useState(false);

  async function submit() {
    const ticket = ticketFrom(value);
    if (!ticket) { setError("That isn’t a login link. Paste the whole link that `friday ui` printed."); return; }
    setBusy(true);
    try {
      setToken((await api.login(ticket)).token);
      history.replaceState(null, "", "/ui/");
      onDone();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "I couldn’t reach the bot. Is it running?");
    } finally { setBusy(false); }
  }

  return (
    <main className="login">
      <h1>F.R.I.D.A.Y.</h1>
      <p>I only open the door for a one-time link from this Mac. In a terminal, run:</p>
      <pre><code>friday ui --open</code></pre>
      <p className="muted">or <code>uv run python -m friday ui</code> in my folder. It prints a link that works once, for five minutes, and keeps this browser signed in for 30 days.</p>
      <label htmlFor="link">Or paste the link here</label>
      <div className="row">
        <input id="link" value={value} onChange={(e) => setValue(e.target.value)} onKeyDown={(e) => e.key === "Enter" && void submit()} placeholder="http://127.0.0.1:47821/ui/#t=…" autoComplete="off" spellCheck={false} />
        <button className="primary" onClick={() => void submit()} disabled={busy || !value.trim()}>Sign in</button>
      </div>
      {error && <p className="error" role="alert">{error}</p>}
    </main>
  );
}
