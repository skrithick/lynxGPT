// The chats of this tab, so that one can be gone back to. They are kept in sessionStorage and nowhere
// else: students share computers, and what they ask is their own.

import { CHATS as KEY } from "../lib/session.ts";
import type { Answer, Turn } from "../lib/types.ts";

export interface Asked {
  id: number;
  question: string;
  /** The answer so far. Its numbers are not links yet: the finished answer has them anew. */
  text: string;
  reply?: Answer;
  problem?: string;
}

/** The older turns in a few lines, for the model: those up to and with the turn `upTo`. */
export interface Memory {
  text: string;
  upTo: number;
}

export interface Chat {
  id: number;
  turns: Asked[];
  memory?: Memory;
}

const KEPT = 20;
const FULL = 6; // as many answered turns are sent word for word; then the older ones are summed up
const FRESH = 2; // but not these: a follow-up is mostly about the last answer
const AT_ONCE = 8; // as many as the server sums up at once

export const STOPPED = "Stopped before the answer was finished.";

/** The chat `id` with `turns`, the newest first; one that is empty is dropped. */
export function put(chats: Chat[], id: number, turns: Asked[]): Chat[] {
  const at = chats.findIndex((chat) => chat.id === id);
  if (!turns.length) return chats.filter((chat) => chat.id !== id);
  if (at < 0) return [{ id, turns }, ...chats].slice(0, KEPT);
  return chats.with(at, { ...chats[at]!, turns });
}

export const asTurn = (t: Asked): Turn => ({ question: t.question, answer: t.reply?.answer ?? "" });

/** The answered turns that the chat's memory does not hold, oldest first. */
export const unsummed = (chat: Chat | undefined): Asked[] =>
  chat?.turns.filter((t) => t.reply && t.id > (chat.memory?.upTo ?? 0)) ?? [];

/** The turns to sum up now; none while few enough are left to send them all. */
export function due(chat: Chat | undefined): Asked[] {
  const left = unsummed(chat);
  return left.length < FULL ? [] : left.slice(0, -FRESH).slice(0, AT_ONCE);
}

const turn = (value: unknown): value is Asked => {
  const t = value as Partial<Asked> | null;
  return typeof t?.id === "number" && typeof t.question === "string" && typeof t.text === "string"
    && (!t.reply || (typeof t.reply.answer === "string" && Array.isArray(t.reply.sources)));
};

const memory = (value: unknown): value is Memory => {
  const m = value as Partial<Memory> | null | undefined;
  return typeof m?.text === "string" && typeof m.upTo === "number";
};

/** What was kept. An answer that was still coming when the page was left counts as stopped. */
export function loadChats(): Chat[] {
  try {
    const kept: unknown = JSON.parse(sessionStorage.getItem(KEY) ?? "[]");
    return (kept as Chat[])
      .filter((chat) => typeof chat?.id === "number" && chat.turns?.length && chat.turns.every(turn))
      .map(({ id, turns, memory: kept }) => ({
        id,
        ...(memory(kept) ? { memory: kept } : {}),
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
