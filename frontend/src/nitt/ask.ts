import { events, request } from "../lib/session.ts";
import type { Answer, Turn } from "../lib/types.ts";

const TURNS_SENT = 6; // as many as the server reads

/** Asks, tells `onText` the answer so far as it is written, and gives the finished one. */
export async function ask(
  question: string, earlier: Turn[], signal: AbortSignal, onText: (soFar: string) => void, summary = "",
): Promise<Answer> {
  let text = "";
  let reply: Answer | null = null;
  for await (const [name, data] of events("nitt/query/stream", {
    method: "POST",
    body: { question, history: earlier.slice(-TURNS_SENT), summary },
    signal: AbortSignal.any([signal, AbortSignal.timeout(120_000)]),
  })) {
    if (name === "text") onText((text += (data as { text: string }).text));
    else if (name === "answer") reply = data as Answer;
  }
  if (!reply) throw new TypeError("the answer broke off");
  return reply;
}

/** The turns of a chat in a few lines, together with those that `summary` sums up already. */
export async function sumUp(turns: Turn[], summary: string, signal: AbortSignal): Promise<string> {
  const reply = await request<{ summary: string }>("nitt/query/summary", {
    method: "POST",
    body: { history: turns, summary },
    signal: AbortSignal.any([signal, AbortSignal.timeout(60_000)]),
  });
  return reply.summary;
}
