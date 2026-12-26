import { useEffect, useRef, useState } from "react";
import { ask } from "./ask.ts";
import { explain } from "./explain.ts";
import { type Asked, type Chat, loadChats, put, saveChats, STOPPED } from "./history.ts";

/** Larger than any id that was kept, so that a new one is never taken. */
let last = 0;
const nextId = () => (last = Math.max(Date.now(), last + 1));

/** The chats of this tab, the one on screen, and the answer being written. */
export function useChats() {
  const [chats, setChats] = useState<Chat[]>(loadChats);
  const [current, setCurrent] = useState(() => chats[0]?.id ?? nextId());
  const [asking, setAsking] = useState(false);
  const running = useRef<{ ctl: AbortController; chat: number; turn: number }>(null);
  const turns = chats.find((chat) => chat.id === current)?.turns ?? [];

  useEffect(() => saveChats(chats), [chats]);
  useEffect(() => () => running.current?.ctl.abort(), []);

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
    const earlier = turns.flatMap((t) => (t.reply ? [{ question: t.question, answer: t.reply.answer }] : []));
    const tell = (part: Partial<Asked>) => {
      if (!signal.aborted) change(chat, id, part);
    };
    setChats((all) => {
      const before = all.find((c) => c.id === chat)?.turns ?? [];
      return put(all, chat, [...before.filter((t) => t.id !== instead), { id, question, text: "" }]);
    });
    setAsking(true);
    let drawn = 0; // pieces may come faster than frames
    try {
      const reply = await ask(question, earlier, signal, (text) => {
        cancelAnimationFrame(drawn);
        drawn = requestAnimationFrame(() => tell({ text }));
      });
      cancelAnimationFrame(drawn);
      tell({ reply });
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
    setAsking(false);
    setChats([]);
    setCurrent(nextId());
  }

  return { chats, current, turns, asking, submit, stop, open, clear, start: () => open(nextId()) };
}
