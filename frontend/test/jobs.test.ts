import { expect, test } from "vitest";
import type { Tracker } from "../src/lib/types.ts";
import { experience, places, posted, salary } from "../src/jobs/format.ts";
import {
  apiQuery, chips, clearFilters, facetQuery, facetRows, isFiltered, jobHref, nearest, PAY, SLIDERS, toggle,
} from "../src/jobs/search.ts";
import { blankForm, describe as inWords, formFrom, toFields, toSearch } from "../src/jobs/tracker.ts";

const p = (text: string) => new URLSearchParams(text);

test("the open job is no part of the search, nor the page of the counts", () => {
  expect(apiQuery(p("q=java&job=7&offset=20"))).toBe("q=java&offset=20&limit=20");
  expect(facetQuery("q=java&offset=20&sort=salary&limit=20")).toBe("q=java&limit=1");
  expect(jobHref(p("q=java"), "a b")).toBe("/jobs/?q=java&job=a+b");
});

test("a filter's value goes on and off, also from a comma-separated link", () => {
  const search = p("skills_all=Java,SQL&city=Chennai");
  toggle(search, "skills_all", "Java", false);
  toggle(search, "city", "Pune", true);
  toggle(search, "city", "Pune", true);
  expect(String(search)).toBe("skills_all=SQL&city=Chennai&city=Pune");
});

test("clearing the filters keeps the words and the order", () => {
  const search = p("q=java&sort=salary&city=Pune&exp=0&min_salary=600000&women=true&site=x&fresher=true");
  expect(isFiltered(search)).toBe(true);
  clearFilters(search);
  expect(String(search)).toBe("q=java&sort=salary");
  expect(isFiltered(search)).toBe(false);
});

test("chips name what is set, and each removes only itself", () => {
  const search = p("city=Pune&work_mode=remote&remote=false&travel=false&women=false");
  const shown = chips(search);
  expect(shown.map((chip) => chip.text)).toEqual(
    ["Location: Pune", "Work mode: Remote", "Remote: no", "No travel", "Not: For women"]);
  shown[0]!.remove(search);
  expect(search.has("city")).toBe(false);
  expect(search.get("work_mode")).toBe("remote");
});

test("a chosen value that has no count keeps its row", () => {
  expect(facetRows({ city: [["Pune", 3]] }, "city", ["Kochi", "Pune"])).toEqual([["Pune", 3], ["Kochi", null]]);
});

test("pay and experience in words", () => {
  const pay = (salary_min: number | null, salary_max: number | null, rest = {}) =>
    salary({ salary_text: null, salary_min, salary_max, salary_currency: "INR", salary_period: "year", ...rest });
  expect(pay(1_200_000, 1_850_000)).toBe("₹12–18.5 LPA");
  expect(pay(null, 900_000)).toBe("Up to ₹9 LPA");
  expect(pay(8_000_000, 12_000_000)).toBe("₹80 LPA–1.2 Cr");
  expect(pay(25_000, null, { salary_period: "month" })).toBe("From ₹25,000 a month");
  expect(pay(null, null)).toBe("");
  expect(pay(5, 9, { salary_currency: "??" })).toBe("?? 5–9");
  expect(experience({ experience_min: 0, experience_max: 1 })).toBe("0–1 yrs");
  expect(experience({ experience_min: 3, experience_max: null })).toBe("3+ yrs");
});

test("a slider stands at the nearest step, and says the value it was given", () => {
  for (const { steps } of SLIDERS) {
    expect(steps.map((step) => nearest(steps, step))).toEqual(steps.map((_, i) => i));
    expect(steps.filter((step) => !step)).toEqual([""]);
    expect(steps[nearest(steps, "x")]).toBe("");
  }
  const at = (key: string, value: string) => {
    const { steps } = SLIDERS.find((s) => s.key === key)!;
    return steps[nearest(steps, value)];
  };
  expect(at("min_salary", "700000")).toBe("600000");
  expect(at("min_salary", "99999999999")).toBe("10000000");
  expect(at("exp", "0")).toBe("0"); // no experience is an answer, not "any"
  expect(at("posted_days", "365")).toBe("90"); // never "any", which would hide that a filter is set
});

test("the value of each slider in words", () => {
  const said = (key: string, ...values: string[]) => values.map(SLIDERS.find((s) => s.key === key)!.text);
  expect(["", "x", "700000", "10000000"].map(PAY.text)).toEqual(
    ["Any pay", "Any pay", "₹7 LPA or more", "₹1 Cr or more"]);
  expect(said("exp", "", "0", "1", "12")).toEqual(
    ["Any experience", "No experience", "1 year of experience", "12 years of experience"]);
  expect(said("posted_days", "", "1", "3", "7", "21", "30", "90")).toEqual(
    ["Any date", "Last 24 hours", "Last 3 days", "Last week", "Last 3 weeks", "Last month", "Last 3 months"]);
  expect(said("cgpa", "", "7", "7.8")).toEqual(["Any CGPA", "7 CGPA", "7.8 CGPA"]);
  expect(said("closing_days", "", "1", "3", "7", "14", "30")).toEqual(
    ["Any closing date", "Closes by tomorrow", "Closes in 3 days", "Closes in a week", "Closes in 2 weeks", "Closes in a month"]);
  for (const { text, aside, unset } of SLIDERS) { // a link may carry anything
    expect(text("abc"), unset).toMatch(/^Any/);
    for (const value of ["abc", "0", "-1", "1e300"]) expect(aside?.(value) ?? "").not.toMatch(/NaN|Invalid/);
  }
});

test("the day a job was posted, and where it is, as the server gives them", () => {
  const at = (days: number) => new Date(Date.now() - days * 864e5).toISOString();
  const said = (posted_at: string | null, posted_or_older = false) => posted({ posted_at, posted_or_older, first_seen_at: at(3) });
  expect(said(at(0.5))).toBe("Posted today");
  expect(said(at(1.5))).toBe("Posted yesterday");
  expect(said(at(30.5), true)).toBe("Posted 30+ days ago");
  expect(said(null)).toBe("Found 3 days ago");
  expect(places({ location: "Pune; Chennai; Delhi; Kochi; Surat" })).toBe("Pune; Chennai; Delhi +2 more");
  expect(places({ location: null })).toBe("");
});

const TRACKER: Tracker = {
  id: 1, company: null, role_keywords: ["java", "backend"], location: "Pune", job_type: "full_time",
  experience_level: null, skills: ["SQL"], min_salary: 600_000, remote: false, active: true,
  email_enabled: true, inapp_enabled: true, created_at: "",
};

test("a tracker in words and as a search", () => {
  expect(inWords(TRACKER)).toBe("java or backend, in Pune, asks for SQL, Full-time, from ₹6,00,000 a year, Not remote");
  expect(String(toSearch(TRACKER))).toBe("q=java&location=Pune&job_type=full_time&min_salary=600000&remote=false&skills_all=SQL");
});

test("the tracker form takes the search on screen, and sends only what is filled in", () => {
  const form = formFrom(p("q=java&city=Pune&work_mode=remote&skills_all=SQL"));
  expect(toFields(form)).toEqual({ role_keywords: ["java"], location: "Pune", skills: ["SQL"], remote: true });
  expect(toFields({ ...blankForm, company: "  " })).toEqual({});
});
