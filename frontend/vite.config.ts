import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";
import { loadEnv, type Plugin } from "vite";
import { mockApi } from "./mock/server.ts";

/** The headers the backend gives its own pages; `vite preview` sends them, so that what a strict
 *  policy would refuse shows before it is hosted. */
const HEADERS = {
  "Content-Security-Policy":
    "default-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
  "Referrer-Policy": "strict-origin-when-cross-origin",
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
};

/** `/` leads to `/jobs/`, and a section's address works without its last slash, as on the backend. */
function addresses(): Plugin {
  const lead: import("vite").Connect.NextHandleFunction = (req, res, next) => {
    const [path = "", query] = (req.url ?? "").split("?");
    const to = path === "/" ? "/jobs/" : /^\/(jobs|jobs\/admin|nitt|sign-in)$/.test(path) ? `${path}/` : null;
    if (!to) return next();
    res.writeHead(307, { Location: query ? `${to}?${query}` : to }).end();
  };
  return {
    name: "lynx-addresses",
    configureServer: (server) => void server.middlewares.use(lead),
    configurePreviewServer: (server) => void server.middlewares.use(lead),
  };
}

export default defineConfig(({ mode }) => {
  const target = loadEnv(mode, import.meta.dirname, "LYNX_").LYNX_API_TARGET ?? "http://127.0.0.1:8000";
  const mock = mode === "mock";
  const proxy = mock ? undefined : { "/api": { target, changeOrigin: true } };
  return {
    appType: "mpa",
    plugins: [react(), addresses(), mock && mockApi()],
    server: { port: 5173, strictPort: true, proxy },
    preview: { port: 4173, strictPort: true, proxy, headers: HEADERS },
    build: {
      assetsInlineLimit: 0, // the policy refuses data: addresses
      rollupOptions: { input: ["index.html", "jobs/index.html", "jobs/admin/index.html", "nitt/index.html", "sign-in/index.html"] },
    },
    test: { environment: "jsdom", include: ["test/**/*.test.{ts,tsx}"] },
  };
});
