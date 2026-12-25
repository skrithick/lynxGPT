import { useSyncExternalStore } from "react";

export type Theme = "system" | "light" | "dark";
const KEY = "lynx-theme"; // public/theme.js reads it before the first paint

const watchers = new Set<() => void>();

const subscribe = (tell: () => void) => {
  watchers.add(tell);
  return () => void watchers.delete(tell);
};

function current(): Theme {
  const { theme } = document.documentElement.dataset;
  return theme === "light" || theme === "dark" ? theme : "system";
}

export const useTheme = () => useSyncExternalStore(subscribe, current);

export function setTheme(theme: Theme): void {
  if (theme === "system") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme;
  try {
    if (theme === "system") localStorage.removeItem(KEY);
    else localStorage.setItem(KEY, theme);
  } catch {
    // storage is blocked: the choice lasts until the page is left
  }
  watchers.forEach((tell) => tell());
}
