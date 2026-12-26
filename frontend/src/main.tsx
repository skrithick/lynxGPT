import { lazy, StrictMode, Suspense } from "react";
import { createRoot } from "react-dom/client";
import { Tooltip } from "radix-ui";
import { SignIn } from "./account/SignIn.tsx";
import { usePath } from "./lib/router.ts";
import { useToken } from "./lib/session.ts";
import "./styles/tokens.css";
import "./styles/base.css";

const JobsPage = lazy(() => import("./jobs/JobsPage.tsx"));
const AdminPage = lazy(() => import("./admin/AdminPage.tsx"));
const NittPage = lazy(() => import("./nitt/NittPage.tsx"));

function App() {
  const path = usePath();
  const token = useToken();
  if (path.startsWith("/jobs/admin")) return <AdminPage />;
  // One account for all of Lynx: signing in comes before any section, and leads to the one asked for.
  if (!token) return <SignIn />;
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
