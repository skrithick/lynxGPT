import { expect, test } from "vitest";
import { address, ago, day, webUrl } from "../src/lib/text.ts";

test("only web addresses become links", () => {
  expect(webUrl("https://nitt.edu/a")).toBe("https://nitt.edu/a");
  expect(webUrl("http://nitt.edu")).toBe("http://nitt.edu/");
  const refused = ["javascript:alert(1)", " JavaScript:alert(1)", "data:text/html,x", "vbscript:x", "file:///c:/", "//nitt.edu", "/jobs/", "", null, undefined];
  for (const bad of refused) expect(webUrl(bad)).toBeNull();
});

test("an address is shown without what says nothing", () => {
  expect(address("https://www.nitt.edu/home/")).toBe("nitt.edu/home");
});

test("times in words", () => {
  const now = Date.parse("2026-12-26T12:00:00Z");
  expect(ago("2026-12-26T11:30:00Z", now)).toBe("30 minutes ago");
  expect(ago("2026-12-25T12:00:00Z", now)).toBe("yesterday");
  expect(ago("2026-12-26T12:05:00Z", now)).toBe("this minute"); // a clock that is ahead
  expect(ago(null)).toBe("");
  expect(day("nonsense")).toBe("");
});
