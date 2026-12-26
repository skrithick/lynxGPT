import { lazy, StrictMode, Suspense, useLayoutEffect } from "react";
import { createRoot } from "react-dom/client";
import { Tooltip } from "radix-ui";
import { nextFrom, SIGN_IN, signInFor } from "./account/gate.ts";
import { SignIn } from "./account/SignIn.tsx";
import { navigate, usePath, useQuery } from "./lib/router.ts";
import { useToken } from "./lib/session.ts";
import "./styles/tokens.css";
import "./styles/base.css";

const JobsPage = lazy(() => import("./jobs/JobsPage.tsx"));
const AdminPage = lazy(() => import("./admin/AdminPage.tsx"));
const NittPage = lazy(() => import("./nitt/NittPage.tsx"));

function Redirect({ to }: { to: string }) {
  useLayoutEffect(() => navigate(to, { replace: true }), [to]);
  return null;
}

function App() {
  const path = usePath();
  const query = useQuery();
  const token = useToken();
  if (path.startsWith("/jobs/admin")) return <AdminPage />;
  // One account for all of Lynx: no section opens without it.
  if (path.startsWith(SIGN_IN)) return token ? <Redirect to={nextFrom(query)} /> : <SignIn />;
  if (!token) return <Redirect to={signInFor(path + query)} />;
  // Keyed by the session, so that nothing of one person is left for the next.
  return path.startsWith("/nitt") ? <NittPage key={token} /> : <JobsPage key={token} />;
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <Tooltip.Provider delayDuration={300}>
      <div id="progress" aria-hidden="true" />
      <Suspense>
        <App />
      </Suspense>
    </Tooltip.Provider>
  </StrictMode>,
);
