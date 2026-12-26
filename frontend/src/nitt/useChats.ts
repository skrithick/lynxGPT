import { useEffect, useRef, useState } from "react";
import type { Answer } from "../lib/types.ts";
import { ask, sumUp } from "./ask.ts";
import { explain } from "./explain.ts";
import {
  type Asked, asTurn, type Chat, due, loadChats, put, saveChats, STOPPED, unsummed,
} from "./history.ts";

/** Larger than any id that was kept, so that a new one is never taken. */
let last = 0;
const nextId = () => (last = Math.max(Date.now(), last + 1));

/** The chats of this tab, the one on screen, and the answer being written. */
export function useChats() {
  const [chats, setChats] = useState<Chat[]>(loadChats);
  const [current, setCurrent] = useState(() => chats[0]?.id ?? nextId());
  const [asking, setAsking] = useState(false);
  const running = useRef<{ ctl: AbortController; chat: number; turn: number }>(null);
  const summing = useRef<AbortController>(null);
  const shown = chats.find((chat) => chat.id === current);
  const turns = shown?.turns ?? [];

  const latest = useRef(chats); // for what goes on after an answer, when `chats` may be an older one

  useEffect(() => {
    latest.current = chats;
    saveChats(chats);
  }, [chats]);
  useEffect(() => () => {
    running.current?.ctl.abort();
    summing.current?.abort();
  }, []);

  /** Sums up the older turns of a chat that has grown long, while nobody waits for it. If it fails,
   *  the last turns are sent as they are, and it is tried again after the next answer. */
  async function remember(id: number, turn: number, reply: Answer) {
    const chat = latest.current.find((c) => c.id === id);
    if (!chat || summing.current) return;
    const old = due({ ...chat, turns: chat.turns.map((t) => (t.id === turn ? { ...t, reply } : t)) });
    if (!old.length) return;
    const ctl = (summing.current = new AbortController());
    try {
      const text = await sumUp(old.map(asTurn), chat.memory?.text ?? "", ctl.signal);
      const memory = { text, upTo: old.at(-1)!.id };
      if (!ctl.signal.aborted) setChats((all) => all.map((c) => (c.id === chat.id ? { ...c, memory } : c)));
    } catch {
      // the chat goes on without it
    }
    if (summing.current === ctl) summing.current = null;
  }

  function change(chat: number, turn: number, part: Partial<Asked>) {
    setChats((all) => {
      const found = all.find((c) => c.id === chat);
      return found ? put(all, chat, found.turns.map((t) => (t.id === turn ? { ...t, ...part } : t))) : all;
    });
  }

  /** Ends the answer being written, keeping what has come. */
  function stop() {
    const run = running.current;
    if (!run) return;
    running.current = null;
    run.ctl.abort();
    setAsking(false);
    change(run.chat, run.turn, { problem: STOPPED });
  }

  /** `instead`: the turn that failed, whose place the question takes. */
  async function submit(question: string, instead?: number) {
    if (running.current || !question) return;
    const chat = current;
    const id = nextId();
    const mine = (running.current = { ctl: new AbortController(), chat, turn: id });
    const { signal } = mine.ctl;
    const tell = (part: Partial<Asked>) => {
      if (!signal.aborted) change(chat, id, part);
    };
    setChats((all) => {
      const asked = all.find((c) => c.id === chat)?.turns ?? [];
      return put(all, chat, [...asked.filter((t) => t.id !== instead), { id, question, text: "" }]);
    });
    setAsking(true);
    let drawn = 0; // pieces may come faster than frames
    try {
      const reply = await ask(question, unsummed(shown).map(asTurn), signal, (text) => {
        cancelAnimationFrame(drawn);
        drawn = requestAnimationFrame(() => tell({ text }));
      }, shown?.memory?.text);
      cancelAnimationFrame(drawn);
      tell({ reply });
      if (!signal.aborted) void remember(chat, id, reply);
    } catch (error) {
      cancelAnimationFrame(drawn);
      tell({ problem: explain(error) });
    }
    if (running.current === mine) {
      running.current = null;
      setAsking(false);
    }
  }

  function open(id: number) {
    if (id === current) return;
    stop();
    setCurrent(id);
  }

  function clear() {
    running.current?.ctl.abort();
    running.current = null;
    summing.current?.abort();
    summing.current = null;
    setAsking(false);
    setChats([]);
    setCurrent(nextId());
  }

  return { chats, current, turns, asking, submit, stop, open, clear, start: () => open(nextId()) };
}
