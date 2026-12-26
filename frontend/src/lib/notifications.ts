// The signed-in person's notifications. Kept outside the pages, so that the bell keeps its count
// from one section to the next, and what was just read stays read while the server is being told.

import { useEffect, useSyncExternalStore } from "react";
import { request } from "./session.ts";
import type { Notification, Notifications } from "./types.ts";

const EVERY_MS = 120_000;

export interface Box {
  items: Notification[];
  /** The sections that could not be asked just now. */
  missing: string[];
  loaded: boolean;
  failed: boolean;
}

const EMPTY: Box = { items: [], missing: [], loaded: false, failed: false };
let last = EMPTY; // as the server gave it
let box = EMPTY; // with what was read since
let owner = ""; // the session that `box` belongs to
let asked = 0; // only the last answer asked for counts
let readHere = new Set<string>();
const watchers = new Set<() => void>();

const key = ({ source, id }: Notification) => `${source} ${id}`;

function show(next: Partial<Box>) {
  last = { ...last, ...next };
  box = { ...last, items: last.items.map((n) => (!n.read && readHere.has(key(n)) ? { ...n, read: true } : n)) };
  watchers.forEach((tell) => tell());
}

const call = <T,>(path: string, body?: unknown) =>
  request<T>(path, { ...(body !== undefined && { method: "POST", body }), signal: AbortSignal.timeout(15_000) });

export async function refresh(token: string): Promise<void> {
  if (token !== owner) {
    owner = token;
    readHere = new Set();
    show(EMPTY);
  }
  const mine = ++asked;
  try {
    const { items, missing } = await call<Notifications>("notifications");
    if (mine === asked) show({ items, missing, loaded: true, failed: false });
  } catch {
    if (mine === asked) show({ failed: true });
  }
}

/** Shows them as read at once, then tells the server; if that fails they are unread again. */
async function mark(read: Notification[], path: string, body: unknown): Promise<void> {
  const token = owner;
  const keys = read.filter((n) => !n.read).map(key);
  if (!keys.length) return;
  keys.forEach((k) => readHere.add(k));
  show({});
  try {
    await call(path, body);
  } catch {
    if (token !== owner) return;
    keys.forEach((k) => readHere.delete(k));
    show({});
    await refresh(token);
  }
}

export const markRead = (n: Notification) => mark([n], "notifications/read", { source: n.source, id: n.id });

export function markAllRead(): Promise<void> {
  // Up to the newest on show of each section: what came since stays unread.
  const up_to: Record<string, string> = {};
  for (const { source, at } of box.items) up_to[source] ??= at;
  return mark(box.items, "notifications/read-all", { up_to });
}

function subscribe(tell: () => void) {
  watchers.add(tell);
  return () => void watchers.delete(tell);
}

/** The notifications of this session, asked for again now and then while the page is looked at. */
export function useNotifications(token: string): Box {
  useEffect(() => {
    const look = () => {
      if (!document.hidden) void refresh(token);
    };
    look();
    const timer = setInterval(look, EVERY_MS);
    document.addEventListener("visibilitychange", look);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", look);
    };
  }, [token]);
  return useSyncExternalStore(subscribe, () => (owner === token ? box : EMPTY));
}
