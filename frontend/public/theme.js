// Runs before the first paint, so that a chosen theme never flashes in the other one.
// A file of its own, because the Content-Security-Policy refuses inline scripts.
try {
  const theme = localStorage.getItem("lynx-theme");
  if (theme === "light" || theme === "dark") document.documentElement.dataset.theme = theme;
} catch {
  // storage is blocked: the system's setting applies
}
