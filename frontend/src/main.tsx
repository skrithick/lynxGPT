import { lazy, StrictMode, Suspense } from "react";
import { createRoot } from "react-dom/client";
import { Tooltip } from "radix-ui";
import { usePath } from "./lib/router.ts";
import "./styles/tokens.css";
import "./styles/base.css";

const JobsPage = lazy(() => import("./jobs/JobsPage.tsx"));
const AdminPage = lazy(() => import("./admin/AdminPage.tsx"));
const NittPage = lazy(() => import("./nitt/NittPage.tsx"));

function App() {
  const path = usePath();
  if (path.startsWith("/jobs/admin")) return <AdminPage />;
  return path.startsWith("/nitt") ? <NittPage /> : <JobsPage />;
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
