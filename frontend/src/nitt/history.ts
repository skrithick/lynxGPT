// The chats of this tab, so that one can be gone back to. They are kept in sessionStorage and nowhere
// else: students share computers, and what they ask is their own.

import { CHATS as KEY } from "../lib/session.ts";
import type { Answer } from "../lib/types.ts";

export interface Asked {
  id: number;
  question: string;
  /** The answer so far. Its numbers are not links yet: the finished answer has them anew. */
  text: string;
  reply?: Answer;
  problem?: string;
}

export interface Chat {
  id: number;
  turns: Asked[];
}

const KEPT = 20;

export const STOPPED = "Stopped before the answer was finished.";

/** The chat `id` with `turns`, the newest first; one that is empty is dropped. */
export function put(chats: Chat[], id: number, turns: Asked[]): Chat[] {
  const at = chats.findIndex((chat) => chat.id === id);
  if (!turns.length) return chats.filter((chat) => chat.id !== id);
  if (at < 0) return [{ id, turns }, ...chats].slice(0, KEPT);
  return chats.with(at, { id, turns });
}

const turn = (value: unknown): value is Asked => {
  const t = value as Partial<Asked> | null;
  return typeof t?.id === "number" && typeof t.question === "string" && typeof t.text === "string"
    && (!t.reply || (typeof t.reply.answer === "string" && Array.isArray(t.reply.sources)));
};

/** What was kept. An answer that was still coming when the page was left counts as stopped. */
export function loadChats(): Chat[] {
  try {
    const kept: unknown = JSON.parse(sessionStorage.getItem(KEY) ?? "[]");
    return (kept as Chat[])
      .filter((chat) => typeof chat?.id === "number" && chat.turns?.length && chat.turns.every(turn))
      .map(({ id, turns }) => ({
        id,
        turns: turns.map((t) => (t.reply || t.problem ? t : { ...t, problem: STOPPED })),
      }));
  } catch {
    return []; // storage is blocked, or holds something else
  }
}

export function saveChats(chats: Chat[]): void {
  try {
    if (chats.length) sessionStorage.setItem(KEY, JSON.stringify(chats));
    else sessionStorage.removeItem(KEY);
  } catch {
    // storage is blocked or full: the chats last until the page is left
  }
}
