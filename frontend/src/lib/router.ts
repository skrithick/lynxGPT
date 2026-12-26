// The address bar is the state: which section, which search, which job.

import { type AnchorHTMLAttributes, createElement, type MouseEvent, useSyncExternalStore } from "react";

const watchers = new Set<() => void>();
const changed = () => watchers.forEach((tell) => tell());

function subscribe(tell: () => void) {
  watchers.add(tell);
  addEventListener("popstate", tell);
  return () => {
    watchers.delete(tell);
    removeEventListener("popstate", tell);
  };
}

export const usePath = () => useSyncExternalStore(subscribe, () => location.pathname);
export const useQuery = () => useSyncExternalStore(subscribe, () => location.search);

export function navigate(to: string, { replace = false, state = null as unknown } = {}): void {
  history[replace ? "replaceState" : "pushState"](state, "", to);
  changed();
}

export const plainClick = (e: MouseEvent) =>
  e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey;

/** A link to another section, without loading the page anew. `onClick` runs first, however it is opened. */
export function Link({ href, onClick, ...rest }: AnchorHTMLAttributes<HTMLAnchorElement> & { href: string }) {
  return createElement("a", {
    ...rest,
    href,
    onClick: (e: MouseEvent<HTMLAnchorElement>) => {
      onClick?.(e);
      if (!plainClick(e)) return;
      e.preventDefault();
      if (href !== location.pathname + location.search) navigate(href);
      scrollTo({ top: 0 });
    },
  });
}
