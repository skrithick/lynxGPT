# Lynx frontend

The pages of LynxGPT as a React app of its own: `/sign-in/`, `/jobs/`, `/jobs/admin/` and `/nitt/`. It talks to the
backend only through `/api/...`. Vite, React, TypeScript, Radix UI and plain CSS.

```sh
npm ci
npm run mock       # http://localhost:5173 with made-up data, no backend
npm run dev        # http://localhost:5173, with /api passed on to http://127.0.0.1:8000
npm run build      # checks the types, then writes dist/
npm run preview    # serves dist/ on port 4173 with the backend's security headers
npm test           # and: npm run typecheck, npm run lint
```

- **Another backend**: set `LYNX_API_TARGET`, in the shell or in `frontend/.env.local`, for `dev` and `preview`.
- **Mock**: any `@nitt.edu` email and password signs in, any admin token works. The words that bring up errors, slow
  replies and empty answers are at the top of `mock/server.ts`. It is never part of a build.
  `npm run preview -- --mode mock` shows the build with it.

## With the real backend

1. In the repository's root: `uv run python server.py`. It needs `.env`; which database goes where is in
   [handoff.md](../handoff.md#connect-the-jobs-database).
2. Here: `npm run dev`, then http://localhost:5173. Accounts made there are real, and so is the cost of questions.

`http://localhost:5173/api/health` says whether both databases answer. A 502 means that the backend is not
running. Vite refuses a second `dev` or `mock` for this folder: stop the first. `src/lib/types.ts` is written by hand
after the routes, so a change there needs one here and in `mock/`.

## Hosting

`dist/` is static files; each address has its own `index.html`, so no rewrite rules are needed. The host
must pass `/api` on to the backend, so that both share one origin: then the backend needs no CORS.
Do not buffer `/api/nitt/query/stream`, which streams. Behind such a proxy the backend needs
`TRUST_PROXY_HEADERS=true`, or all visitors share one limit on questions. Send the headers in
`vite.config.ts` (`HEADERS`) with the pages. Nothing inline is needed; the console then reports a few
`<style>` elements of Radix as refused, whose rules are in `src/styles/base.css`.

## Where things are

| Path | Holds |
| --- | --- |
| `src/lib/` | session and requests, the event stream, addresses, Markdown, theme |
| `src/ui/` | the shell (sidebar and panel), the bell with its notifications, sheets, menus, boxes: Radix with our classes |
| `src/account/` | signing in, one account for all of Lynx. Without a session `/jobs/` and `/nitt/` lead to `/sign-in/`. This hides the pages only: what guards data is the backend |
| `src/jobs/`, `src/admin/`, `src/nitt/` | one page each; the admin page has a token of its own |
| `src/styles/tokens.css` | every colour, light and dark |
| `public/` | fonts, icons, and the script that sets the theme before the first paint |

## Kept in the browser

| What | Where |
| --- | --- |
| the session token of Lynx, the chosen theme, whether the sidebar is narrow | `localStorage` |
| the admin token; the last 20 NITT chats of the tab, with the summary of a long one (`src/nitt/history.ts`) | `sessionStorage` |

Questions to NITT are private and computers are shared: they are never put in `localStorage` or sent
anywhere to be kept, and "Clear recent chats" in the sidebar removes them.

Text from the API is data: it is rendered as text or through `src/lib/markdown.tsx`, never as HTML, and
an address becomes a link only through `webUrl`.
