import { beforeEach, expect, test } from "vitest";
import { type Asked, due, loadChats, put, saveChats, STOPPED, unsummed } from "../src/nitt/history.ts";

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

const answered = (...ids: number[]) => ids.map((id) => turn(id, { reply: { answer: `a${id}`, sources: [] } }));
const ids = (turns: Asked[]) => turns.map((t) => t.id);

test("after six answers all but the last two are summed up, and then again four later", () => {
  expect(due({ id: 1, turns: answered(1, 2, 3, 4, 5) })).toEqual([]);
  expect(ids(due({ id: 1, turns: answered(1, 2, 3, 4, 5, 6) }))).toEqual([1, 2, 3, 4]);
  const memory = { text: "of 2nd year", upTo: 4 };
  const later = { id: 1, memory, turns: answered(1, 2, 3, 4, 5, 6, 7, 8, 9) };
  expect(ids(unsummed(later))).toEqual([5, 6, 7, 8, 9]);
  expect(due(later)).toEqual([]);
  expect(ids(due({ ...later, turns: answered(1, 2, 3, 4, 5, 6, 7, 8, 9, 10) }))).toEqual([5, 6, 7, 8]);
});

test("questions without an answer are not summed up, and no more at once than the server takes", () => {
  const some = [...answered(1, 2, 3), turn(4, { problem: "no" }), ...answered(5, 6)];
  expect(due({ id: 1, turns: some })).toEqual([]);
  const many = answered(...Array.from({ length: 15 }, (_, i) => i + 1));
  expect(ids(due({ id: 1, turns: many }))).toEqual([1, 2, 3, 4, 5, 6, 7, 8]);
});

test("a chat keeps its memory when it grows and when the page is loaded again", () => {
  const memory = { text: "of 2nd year", upTo: 1 };
  const chats = put([{ id: 7, turns: answered(1), memory }], 7, answered(1, 2));
  expect(chats[0]!.memory).toEqual(memory);
  saveChats(chats);
  expect(loadChats()[0]!.memory).toEqual(memory);
  saveChats([{ id: 7, turns: answered(1), memory: { text: 3 } as never }]);
  expect(loadChats()[0]).not.toHaveProperty("memory");
});
