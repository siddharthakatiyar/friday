# F.R.I.D.A.Y. web UI

React, Vite and TypeScript. The bot's portal serves the build at `/ui/`; the build output (`../friday/web/static/`) is committed, so running the bot needs no node.

```bash
npm ci          # install the exact versions in package-lock.json
npm test        # vitest
npm run build   # type-check, then rebuild ../friday/web/static (commit it)
npm run dev     # dev server on :5173, /api proxied to 127.0.0.1:47821 (open the link `friday ui` prints with the port changed to 5173: the session token is per origin, so the dev origin signs in on its own)
```

Rules: no CDN or external request at runtime (the page works offline and under a CSP with `default-src 'none'`); model and user text is rendered only through `src/markdown.tsx`, which builds React elements and never HTML strings; keep dependencies few and exactly pinned.
