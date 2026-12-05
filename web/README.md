# F.R.I.D.A.Y. web UI

React, Vite and TypeScript. The bot's portal serves the build at `/ui/`; the build output (`../friday/web/static/`) is committed, so running the bot needs no node.

```bash
npm ci          # install the exact versions in package-lock.json
npm test        # vitest
npm run build   # type-check, then rebuild ../friday/web/static (commit it)
npm run dev     # dev server on :5173, /api proxied to 127.0.0.1:47821 (open http://localhost:5173/ui/: there is no login; the dev server keeps the browser's `Origin` and `Host`, which is what the server's same-origin check compares)
```

Every request carries `X-Friday: 1` (`api.ts`, `sse.ts`): the server refuses POSTs and the event stream without it, which keeps pages on other origins out. There is no sign-in and no token in the client.

Rules: no CDN or external request at runtime (the page works offline and under a CSP with `default-src 'none'`; the three fonts come from `@fontsource` packages and are bundled into `static/assets` by the build); model and user text is rendered only through `src/markdown.tsx`, which builds React elements and never HTML strings; keep dependencies few and exactly pinned.

Layout of `src/`: `App.tsx` (stream, routes: data flow only) hands the screens to `Shell.tsx` (rail, main pane, desk, drawer, modal, palette, shortcuts). Presentation is split from logic so it can be tested without a browser: `presenceState.ts` (state mapping and her one-line status) and `presenceEngine.ts` (the canvas ring), `copy.ts` (her voice), `deskData.ts`, `draft.ts` (the create-ticket form: drafted vs edited, validation, the create body), `ticket.ts`, and the views `TicketDrawer.tsx` / `CreateTicket.tsx` (`*View` components take props and render, the wrappers fetch). Every ticket key goes through `TicketCtx.tsx`.
