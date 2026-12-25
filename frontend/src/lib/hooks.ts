import { useCallback, useEffect, useRef, useSyncExternalStore } from "react";
import { request } from "./session.ts";

export function useMedia(query: string): boolean {
  const subscribe = useCallback(
    (tell: () => void) => {
      const media = matchMedia(query);
      media.addEventListener("change", tell);
      return () => media.removeEventListener("change", tell);
    },
    [query],
  );
  return useSyncExternalStore(subscribe, () => matchMedia(query).matches);
}

/** The open job stands beside the list, not over it. */
export const WIDE = "(min-width: 1001px)";
export const PHONE = "(max-width: 800px)";

/** A function that always sees the latest render, for listeners and timers. */
export function useLatest<A extends unknown[], R>(fn: (...args: A) => R): (...args: A) => R {
  const latest = useRef(fn);
  useEffect(() => {
    latest.current = fn;
  });
  return useCallback((...args: A) => latest.current(...args), []);
}

let busy = 0;

/** Shows the bar at the top of the page while `work` runs. */
export async function showBusy<T>(work: Promise<T>): Promise<T> {
  document.body.classList.toggle("loading", ++busy > 0);
  try {
    return await work;
  } finally {
    document.body.classList.toggle("loading", --busy > 0);
  }
}

/** GET JSON, cancelled by `signal` or after 15 seconds. */
export const get = <T>(path: string, signal: AbortSignal): Promise<T> =>
  showBusy(request<T>(path, { signal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]) }));

export const isTimeout = (error: unknown) => error instanceof DOMException && error.name === "TimeoutError";
