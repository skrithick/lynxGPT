// The signed-in person: the token, and the requests that carry it.

import { useSyncExternalStore } from "react";
import { readEvents, type ServerEvent } from "./sse.ts";
import type { SignedIn, User } from "./types.ts";

const TOKEN = "lynx-token";
/** Where the NITT page keeps the chats of a tab. They go with the session: computers are shared. */
export const CHATS = "lynx-nitt-chats";

/** A refusal by the server; `status` tells it from a network that failed. */
export class ApiError extends Error {
  readonly status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

export interface Options {
  method?: string;
  body?: unknown;
  signal?: AbortSignal;
}

/** Whose session it is. Kept in memory only, with the token it belongs to. */
let owner: { token: string; email: string } | null = null;
/** Why the last session ended, for the sign-in form. */
let ended = "";
const watchers = new Set<() => void>();
const changed = () => watchers.forEach((tell) => tell());

const getToken = () => localStorage.getItem(TOKEN);

function setToken(token: string | null, why = "") {
  if (token) localStorage.setItem(TOKEN, token);
  else {
    localStorage.removeItem(TOKEN);
    sessionStorage.removeItem(CHATS);
  }
  if (!token) owner = null;
  ended = why;
  changed();
}

function subscribe(tell: () => void) {
  // Signing out in one tab signs out the others, and each forgets its own chats.
  const stored = (e: StorageEvent) => {
    if (e.key !== TOKEN && e.key !== null) return;
    sessionStorage.removeItem(CHATS);
    tell();
  };
  watchers.add(tell);
  addEventListener("storage", stored);
  return () => {
    watchers.delete(tell);
    removeEventListener("storage", stored);
  };
}

export const useToken = () => useSyncExternalStore(subscribe, getToken);
/** The email of the signed-in person, or "" while it is not known. */
export const useEmail = () => useSyncExternalStore(subscribe, () => (owner && owner.token === getToken() ? owner.email : ""));
export const useEnded = () => useSyncExternalStore(subscribe, () => ended);

async function send(path: string, { method = "GET", body, signal }: Options = {}): Promise<Response> {
  const token = getToken();
  const res = await fetch(`/api/${path}`, {
    method,
    headers: {
      ...(token && { Authorization: `Bearer ${token}` }),
      ...(body !== undefined && { "Content-Type": "application/json" }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  });
  // Compared, because an answer to the last session may arrive after a new one has begun.
  if (res.status === 401 && token && token === getToken()) {
    setToken(null, "Your session has ended. Sign in again.");
  }
  if (!res.ok) {
    const problem = await res.json().catch(() => null);
    throw new ApiError(problem?.error?.message || `HTTP ${res.status}`, res.status);
  }
  return res;
}

/** Calls the API; gives the JSON, or null for an empty answer. A refused token ends the session. */
export async function request<T>(path: string, options?: Options): Promise<T> {
  const res = await send(path, options);
  return (res.status === 204 ? null : await res.json()) as T;
}

/** Calls a route that answers with server-sent events. Its `error` event is thrown. */
export async function* events(path: string, options?: Options): AsyncGenerator<ServerEvent> {
  const res = await send(path, options);
  if (!res.body) return;
  for await (const event of readEvents(res.body)) {
    if (event[0] === "error") {
      throw new ApiError((event[1] as { message: string }).message, res.status);
    }
    yield event;
  }
}

export async function signIn(email: string, password: string, create: boolean): Promise<void> {
  const { token, user } = await request<SignedIn>(`auth/${create ? "register" : "login"}`, {
    method: "POST",
    body: { email, password },
    signal: AbortSignal.timeout(15_000),
  });
  owner = { token, email: user.email };
  setToken(token);
}

/** Asks the server whose session this is, unless it is known: the page was loaded with a token. */
export async function loadEmail(): Promise<void> {
  const token = getToken();
  if (!token || owner?.token === token) return;
  try {
    const { email } = await request<User>("auth/me", { signal: AbortSignal.timeout(15_000) });
    if (token !== getToken()) return;
    owner = { token, email };
    changed();
  } catch {
    // the menu does without it, and asks again when it is opened
  }
}

export function signOut(): void {
  // The page forgets the token either way; the server is told so that it stops working.
  request("auth/logout", { method: "POST" }).catch(() => {});
  setToken(null);
}
