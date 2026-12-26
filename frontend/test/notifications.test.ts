import { createElement, useEffect } from "react";
import { flushSync } from "react-dom";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { type Box, markAllRead, markRead, refresh, useNotifications } from "../src/lib/notifications.ts";
import type { Notification } from "../src/lib/types.ts";
import { hrefOf } from "../src/ui/Bell.tsx";

const fetched = vi.fn<typeof fetch>();
const note = (source: string, id: string, at: string, read = false): Notification => ({ source, id, title: id, detail: "", at, read });
const LIST = [note("jobs", "a", "2026-12-26T10:00:00.123456Z"), note("nitt", "a", "2026-12-26T09:00:00Z"), note("jobs", "b", "2026-12-25T09:00:00Z")];
const answer = (items: Notification[], missing: string[] = []) => Response.json({ items, unread: 0, missing });

let seen: Box;
let root: Root;
let sessions = 0;
let token = "";
const unread = () => seen.items.filter((n) => !n.read).map((n) => `${n.source} ${n.id}`);
const settle = () => vi.waitFor(() => expect(seen.loaded || seen.failed).toBe(true));
const shows = (left: string[]) => vi.waitFor(() => expect(unread()).toEqual(left));
const sent = (call: number) => JSON.parse(String(fetched.mock.calls[call]![1]!.body));

function Watch({ of }: { of: string }) {
  const box = useNotifications(of);
  useEffect(() => {
    seen = box;
  }, [box]);
  return null;
}

beforeEach(() => {
  fetched.mockReset();
  vi.stubGlobal("fetch", fetched);
  token = `session-${++sessions}`;
  root = createRoot(document.createElement("div"));
});
afterEach(() => {
  flushSync(() => root.unmount());
  vi.unstubAllGlobals();
});
const show = () => flushSync(() => root.render(createElement(Watch, { of: token })));

test("one that is opened is read at once, and stays so when an older answer arrives", async () => {
  fetched.mockResolvedValueOnce(answer(LIST));
  show();
  await settle();
  expect(unread()).toEqual(["jobs a", "nitt a", "jobs b"]);
  const late = Promise.withResolvers<Response>();
  const taken = Promise.withResolvers<Response>();
  fetched.mockReturnValueOnce(late.promise).mockReturnValueOnce(taken.promise);
  const stale = refresh(token); // asked before it was read
  const told = markRead(LIST[0]!);
  await shows(["nitt a", "jobs b"]); // before the server took it, and not the other section's "a"
  expect(sent(2)).toEqual({ source: "jobs", id: "a" });
  late.resolve(answer([...LIST, note("nitt", "c", "2026-12-24T09:00:00Z")]));
  await stale;
  await shows(["nitt a", "jobs b", "nitt c"]);
  taken.resolve(new Response(null, { status: 204 }));
  await told;
  await markRead({ ...LIST[0]!, read: true });
  expect(fetched).toHaveBeenCalledTimes(3); // nothing to tell
});

test("reading all goes up to the newest shown of each section", async () => {
  fetched.mockResolvedValueOnce(answer(LIST)).mockResolvedValueOnce(new Response(null, { status: 204 }));
  show();
  await settle();
  await markAllRead();
  await shows([]);
  expect(sent(1)).toEqual({ up_to: { jobs: "2026-12-26T10:00:00.123456Z", nitt: "2026-12-26T09:00:00Z" } });
  fetched.mockResolvedValueOnce(answer([note("jobs", "new", "2026-12-26T11:00:00Z"), ...LIST]));
  await refresh(token);
  await shows(["jobs new"]);
});

test("what the server did not take is unread again", async () => {
  fetched.mockResolvedValueOnce(answer(LIST)).mockRejectedValueOnce(new TypeError("offline")).mockRejectedValueOnce(new TypeError("offline"));
  show();
  await settle();
  await markRead(LIST[2]!);
  await vi.waitFor(() => expect(seen.failed).toBe(true));
  await shows(["jobs a", "nitt a", "jobs b"]);
});

test("nothing of one session is shown in the next", async () => {
  fetched.mockResolvedValueOnce(answer(LIST));
  show();
  await settle();
  token = `session-${++sessions}`;
  fetched.mockReturnValueOnce(new Promise(() => {}));
  show();
  expect(seen).toMatchObject({ items: [], loaded: false });
});

test("where a notification leads", () => {
  expect(hrefOf({ source: "nitt", id: "7" }, "/jobs/", "?q=java")).toBe("/nitt/?notice=7");
  expect(hrefOf({ source: "jobs", id: "x" }, "/jobs/", "?q=java&job=old")).toBe("/jobs/?q=java&job=x");
  expect(hrefOf({ source: "jobs", id: "x" }, "/nitt/", "?notice=7")).toBe("/jobs/?job=x");
});
