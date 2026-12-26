import { beforeEach, expect, test } from "vitest";
import { type Asked, loadChats, put, saveChats, STOPPED } from "../src/nitt/history.ts";

const turn = (id: number, part: Partial<Asked> = {}): Asked => ({ id, question: `q${id}`, text: "", ...part });

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
});

test("a new chat comes first, a changed one stays in place, an empty one goes", () => {
  let chats = put(put([], 1, [turn(1)]), 2, [turn(2)]);
  expect(chats.map((c) => c.id)).toEqual([2, 1]);
  chats = put(chats, 1, [turn(1), turn(3)]);
  expect(chats.map((c) => c.id)).toEqual([2, 1]);
  expect(put(chats, 2, []).map((c) => c.id)).toEqual([1]);
});

test("only the newest twenty are kept", () => {
  let chats = put([], 0, [turn(0)]);
  for (let id = 1; id <= 25; id++) chats = put(chats, id, [turn(id)]);
  expect(chats).toHaveLength(20);
  expect(chats[0]!.id).toBe(25);
});

test("chats are kept for this tab only, and an unfinished answer comes back as stopped", () => {
  saveChats(put([], 7, [turn(1, { reply: { answer: "a", sources: [] } }), turn(2, { text: "half" })]));
  expect(localStorage).toHaveLength(0);
  const [chat] = loadChats();
  expect(chat!.turns.map((t) => t.problem)).toEqual([undefined, STOPPED]);
  expect(chat!.turns[1]!.text).toBe("half");
  saveChats([]);
  expect(sessionStorage).toHaveLength(0);
});

test("what is not a chat is left out", () => {
  for (const kept of ["not json", "{}", '[{"id":1}]', '[{"id":1,"turns":[{"question":2}]}]', "[null]"]) {
    sessionStorage.setItem("lynx-nitt-chats", kept);
    expect(loadChats()).toEqual([]);
  }
});
