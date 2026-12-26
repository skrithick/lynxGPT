import { createElement } from "react";
import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ApiError, CHATS, events, loadEmail, request, signIn, signOut, useEmail, useToken } from "../src/lib/session.ts";
import { ask } from "../src/nitt/ask.ts";

const TOKEN = "lynx-token";
const fetched = vi.fn<typeof fetch>();
const json = (body: unknown, status = 200) => Response.json(body, { status });
const refusal = (status: number, message: string) => json({ error: { code: "x", message } }, status);

beforeEach(() => {
  localStorage.clear();
  fetched.mockReset();
  vi.stubGlobal("fetch", fetched);
});
afterEach(() => vi.unstubAllGlobals());

const headers = (call = 0) => fetched.mock.calls[call]![1]!.headers as Record<string, string>;

test("signing in keeps the token, and requests carry it", async () => {
  fetched.mockResolvedValueOnce(json({ token: "t1", user: { email: "a@nitt.edu" } })).mockResolvedValueOnce(json([]));
  await signIn("a@nitt.edu", "secret-word", false);
  expect(fetched.mock.calls[0]![0]).toBe("/api/auth/login");
  expect(headers().Authorization).toBeUndefined();
  await request("jobs/trackers");
  expect(headers(1).Authorization).toBe("Bearer t1");
});

test("a refused sign-in keeps nothing and says why", async () => {
  fetched.mockResolvedValue(refusal(401, "invalid email or password"));
  await expect(signIn("a@nitt.edu", "x", false)).rejects.toMatchObject({ message: "invalid email or password", status: 401 });
  expect(localStorage.getItem(TOKEN)).toBeNull();
});

test("a refused token ends the session", async () => {
  localStorage.setItem(TOKEN, "old");
  fetched.mockResolvedValue(refusal(401, "invalid or expired session"));
  await expect(request("jobs")).rejects.toBeInstanceOf(ApiError);
  expect(localStorage.getItem(TOKEN)).toBeNull();
});

test("a late refusal of the last session leaves the new one alone", async () => {
  localStorage.setItem(TOKEN, "old");
  fetched.mockImplementation(async () => {
    localStorage.setItem(TOKEN, "new");
    return refusal(401, "invalid or expired session");
  });
  await expect(request("jobs")).rejects.toBeInstanceOf(ApiError);
  expect(localStorage.getItem(TOKEN)).toBe("new");
});

test("signing out forgets the token at once, and tells the server", () => {
  localStorage.setItem(TOKEN, "t1");
  fetched.mockRejectedValue(new TypeError("offline"));
  sessionStorage.setItem(CHATS, "[]");
  signOut();
  expect(localStorage.getItem(TOKEN)).toBeNull();
  expect(sessionStorage.getItem(CHATS)).toBeNull();
  expect(fetched.mock.calls[0]![0]).toBe("/api/auth/logout");
  expect(headers().Authorization).toBe("Bearer t1");
});

test("signing out in another tab makes this one forget its chats", () => {
  const root = createRoot(document.createElement("div"));
  const Watch = () => useToken();
  flushSync(() => root.render(createElement(Watch)));
  sessionStorage.setItem(CHATS, "[]");
  dispatchEvent(new StorageEvent("storage", { key: "lynx-theme" }));
  expect(sessionStorage.getItem(CHATS)).toBe("[]");
  dispatchEvent(new StorageEvent("storage", { key: TOKEN }));
  expect(sessionStorage.getItem(CHATS)).toBeNull();
  flushSync(() => root.unmount());
});

test("an empty answer is null", async () => {
  fetched.mockResolvedValue(new Response(null, { status: 204 }));
  expect(await request("x", { method: "DELETE" })).toBeNull();
});

const stream = (...sent: [string, unknown][]) =>
  new Response(sent.map(([name, data]) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`).join(""));

test("an error inside a stream is thrown", async () => {
  fetched.mockResolvedValue(stream(["text", { text: "a" }], ["error", { code: "llm", message: "broke off" }]));
  const seen: string[] = [];
  await expect(async () => {
    for await (const [name] of events("nitt/query/stream")) seen.push(name);
  }).rejects.toThrow("broke off");
  expect(seen).toEqual(["text"]);
});

test("asking tells the text so far, sends the last six turns, and gives the answer", async () => {
  const reply = { answer: "ab [1]", sources: [] };
  fetched.mockResolvedValue(stream(["text", { text: "a" }], ["text", { text: "b" }], ["answer", reply]));
  const turns = ["1", "2", "3", "4", "5", "6", "7", "8"].map((question) => ({ question, answer: "" }));
  const seen: string[] = [];
  expect(await ask("q", turns, new AbortController().signal, (t) => seen.push(t), "of 2nd year")).toEqual(reply);
  expect(seen).toEqual(["a", "ab"]);
  const body = JSON.parse(fetched.mock.calls[0]![1]!.body as string);
  expect(body.history.map((t: { question: string }) => t.question)).toEqual(["3", "4", "5", "6", "7", "8"]);
  expect(body.summary).toBe("of 2nd year");
});

test("a stream without its answer is a failure", async () => {
  fetched.mockResolvedValue(stream(["text", { text: "a" }]));
  await expect(ask("q", [], new AbortController().signal, () => {})).rejects.toThrow("broke off");
});

test("the email comes with signing in, or is asked for once when the page is loaded again", async () => {
  const seen = document.createElement("div");
  const root = createRoot(seen);
  flushSync(() => root.render(createElement(() => useEmail() || "nobody")));
  const shows = (text: string) => vi.waitFor(() => expect(seen.textContent).toBe(text));
  fetched.mockResolvedValueOnce(json({ token: "t1", user: { email: "a@nitt.edu" } }));
  await signIn("a@nitt.edu", "secret-word", false);
  await shows("a@nitt.edu");
  await loadEmail();
  expect(fetched).toHaveBeenCalledTimes(1);

  localStorage.setItem(TOKEN, "t2"); // another session, whose owner this page does not know
  fetched.mockResolvedValueOnce(json({ email: "b@nitt.edu" }));
  await loadEmail();
  await shows("b@nitt.edu");
  await loadEmail();
  expect(fetched).toHaveBeenCalledTimes(2);

  fetched.mockResolvedValueOnce(new Response(null, { status: 204 }));
  signOut();
  await shows("nobody");
  flushSync(() => root.unmount());
});
