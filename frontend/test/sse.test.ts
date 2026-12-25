import { expect, test } from "vitest";
import { readEvents, type ServerEvent } from "../src/lib/sse.ts";

const bytes = (text: string) => new TextEncoder().encode(text);

async function read(pieces: Uint8Array[]): Promise<ServerEvent[]> {
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const piece of pieces) controller.enqueue(piece);
      controller.close();
    },
  });
  const out: ServerEvent[] = [];
  for await (const event of readEvents(body)) out.push(event);
  return out;
}

const TEXT = 'event: text\ndata: {"text":"₹24,000\\n\\nநன்றி"}\n\nevent: answer\ndata: {"answer":"x","sources":[]}\n\n';
const EVENTS: ServerEvent[] = [["text", { text: "₹24,000\n\nநன்றி" }], ["answer", { answer: "x", sources: [] }]];

test("events that come whole", async () => {
  expect(await read([bytes(TEXT)])).toEqual(EVENTS);
});

test("events cut anywhere, also inside a letter", async () => {
  expect(await read([...bytes(TEXT)].map((byte) => Uint8Array.of(byte)))).toEqual(EVENTS);
});

test("an event that breaks off is dropped", async () => {
  expect(await read([bytes(TEXT.slice(0, -1))])).toEqual(EVENTS.slice(0, 1));
});
