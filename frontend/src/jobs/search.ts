// The search in the address: its parameters, and what they are called.

import type { Facets } from "../lib/types.ts";
import { count, day } from "../lib/text.ts";
import { label, salary } from "./format.ts";

export const LIMIT = 20;

/** Filters that may have several values. */
export const LIST_KEYS = [
  "city", "company", "category", "skills_all", "job_type", "work_mode",
  "level", "industry", "degree", "branch", "grad_year", "shift", "benefits",
] as const;

type Options = readonly (readonly [value: string, text: string])[];

/** A filter with one value, chosen on a slider. */
export interface Steps {
  key: string;
  name: string;
  /** What its button says while nothing is set. */
  unset: string;
  /** Where the slider stops, closer together where most answers are. "" is any. */
  steps: readonly string[];
  text: (value: string) => string;
  /** The same said another way, beside it. */
  aside?: (value: string) => string;
  ends: readonly [string, string];
  /** What becomes of the jobs that don't say. */
  note: string;
}

/** Anything can stand in a link. */
const isNumber = (value: string) => value !== "" && !Number.isNaN(Number(value));

/** The step nearest to a value: a shared link may carry any. */
export function nearest(steps: readonly string[], value: string): number {
  if (!isNumber(value)) return steps.indexOf("");
  const off = steps.map((step) => (step ? Math.abs(Number(step) - Number(value)) : Infinity));
  return off.indexOf(Math.min(...off));
}

const texts = (...steps: number[]) => steps.map(String);
const upTo = (last: number) => Array.from({ length: last + 1 }, (_, n) => n);

/** "Last week", "Closes in 3 days": weeks and months where the days make whole ones. */
function span(days: number, one: string): string {
  const [n, unit] = days % 30 === 0 ? [days / 30, "month"] : days % 7 === 0 ? [days / 7, "week"] : [days, "day"];
  return n === 1 ? `${one}${unit}` : `${n} ${unit}s`;
}

/** The date so many days from now, at most the ten years that the server takes. */
const inDays = (days: string, sign: 1 | -1) =>
  day(new Date(Date.now() + sign * Math.min(Number(days) || 0, 3650) * 864e5).toISOString());

export const PAY: Steps = {
  key: "min_salary", name: "Minimum pay", unset: "Minimum pay",
  steps: ["", ...[2, 3, 4, 5, 6, 8, 10, 12, 15, 18, 20, 25, 30, 40, 50, 75, 100].map((lakh) => String(lakh * 100_000))],
  text: (value) => {
    const pay = Number(value) || null;
    const said = salary({
      salary_text: null, salary_min: pay, salary_max: pay, salary_currency: "INR", salary_period: "year",
    });
    return said ? `${said} or more` : "Any pay";
  },
  aside: (value) => `about ₹${count(Math.round(Number(value) / 12_000) * 1000)} a month`,
  ends: ["Any", "₹1 Cr"],
  note: "Jobs that don't state their pay in rupees are left out once you set this.",
};

/** The filters with a slider, in the order of their buttons. */
export const SLIDERS: readonly Steps[] = [
  {
    key: "exp", name: "Your experience", unset: "Experience",
    steps: ["", ...texts(...upTo(10), 12, 15, 20)],
    text: (years) => (!isNumber(years) ? "Any experience" : years === "0" ? "No experience"
      : `${years} ${years === "1" ? "year" : "years"} of experience`),
    ends: ["Any", "20 years"],
    note: "Most jobs that don't say how many years they want are left out once you set this.",
  },
  PAY,
  {
    key: "posted_days", name: "Posted within", unset: "Any date",
    steps: [...texts(1, 2, 3, 4, 5, 7, 10, 14, 21, 30, 60, 90), ""],
    text: (days) => (!Number(days) ? "Any date" : days === "1" ? "Last 24 hours" : `Last ${span(Number(days), "")}`),
    aside: (days) => `since ${inDays(days, -1)}`,
    ends: ["24 hours", "Any"],
    note: "A job that doesn't give its date counts from the day we found it.",
  },
  {
    key: "cgpa", name: "Your CGPA", unset: "CGPA",
    steps: ["", ...upTo(50).map((n) => String((50 + n) / 10))],
    text: (cgpa) => (isNumber(cgpa) ? `${cgpa} CGPA` : "Any CGPA"),
    ends: ["Any", "10"],
    note: "Jobs that ask for more are left out. Those that don't name a CGPA stay.",
  },
  {
    key: "closing_days", name: "Last day to apply", unset: "Closing",
    steps: [...texts(1, 2, 3, 5, 7, 10, 14, 21, 30, 60, 90), ""],
    text: (days) => (!isNumber(days) ? "Any closing date" : days === "0" ? "Closes today"
      : days === "1" ? "Closes by tomorrow" : `Closes in ${span(Number(days), "a ")}`),
    aside: (days) => `by ${inDays(days, 1)}`,
    ends: ["Tomorrow", "Any"],
    note: "Only jobs that give a last day to apply are shown once you set this.",
  },
];

export const TRACKER_TYPES: Options = ["full_time", "part_time", "contract", "internship", "temporary"]
  .map((type) => [type, label(type)]);

/** Yes-or-no filters, with the one answer that is worth a box. */
export const FLAGS = [
  ["salary_shown", "true", "Pay is shown"],
  ["relocation", "true", "Relocation help"],
  ["travel", "false", "No travel"],
  ["walk_in", "true", "Walk-in interview"],
  ["women", "true", "For women"],
] as const;

/** These have no control; a shared link may carry them, so they show as chips. */
export const LINK_KEYS = [
  "location", "remote", "experience_level", "country", "posted_after", "site",
] as const;

export const FACETS = [
  ["city", "Location"], ["work_mode", "Work mode"], ["job_type", "Job type"],
  ["level", "Level"], ["category", "Category"], ["industry", "Industry"], ["company", "Company"],
  ["degree", "Degree asked for"], ["branch", "Branch"], ["grad_year", "Passing-out year"],
  ["shift", "Shift"], ["benefits", "Benefits"],
] as const;

const FILTER_KEYS: readonly string[] = [
  ...LIST_KEYS, "fresher", ...SLIDERS.map(({ key }) => key), ...FLAGS.map(([key]) => key), ...LINK_KEYS,
];

const CHIP_NAMES: Record<string, string> = {
  city: "Location", company: "Company", category: "Category", skills_all: "Skill", job_type: "Type",
  work_mode: "Work mode", location: "Location", remote: "Remote", experience_level: "Level",
  country: "Country", posted_after: "Posted after", site: "Board", level: "Level",
  industry: "Industry", degree: "Degree", branch: "Branch", grad_year: "Passing out",
  shift: "Shift", benefits: "Benefit",
};

export type Change = (p: URLSearchParams) => void;

/** The values of a list filter. `skills_all` may also arrive comma-separated. */
export const values = (p: URLSearchParams, key: string): string[] =>
  key === "skills_all" ? p.getAll(key).flatMap((v) => v.split(",")).filter(Boolean) : p.getAll(key);

export function set(p: URLSearchParams, key: string, value: string | false): void {
  if (value) p.set(key, value);
  else p.delete(key);
}

export function toggle(p: URLSearchParams, key: string, value: string, on: boolean): void {
  const rest = values(p, key).filter((v) => v !== value);
  p.delete(key);
  for (const v of on ? [...rest, value] : rest) p.append(key, v);
}

export function clearFilters(p: URLSearchParams): void {
  for (const key of FILTER_KEYS) p.delete(key);
}

export const isFiltered = (p: URLSearchParams): boolean => FILTER_KEYS.some((key) => p.has(key));

/** The address of a search on the jobs page. */
export const href = (p: URLSearchParams): string => (String(p) ? `/jobs/?${p}` : "/jobs/");

export function jobHref(p: URLSearchParams, id: string): string {
  const next = new URLSearchParams(p);
  next.set("job", id);
  return href(next);
}

/** What is asked of the API: the address without the open job, and the page's size. */
export function apiQuery(p: URLSearchParams): string {
  const query = new URLSearchParams(p);
  query.delete("job");
  query.set("limit", String(LIMIT));
  return String(query);
}

/** The part of a query that the counts beside the filters depend on. */
export function facetQuery(query: string): string {
  const p = new URLSearchParams(query);
  p.delete("offset");
  p.delete("sort");
  p.set("limit", "1");
  return String(p);
}

export interface Chip {
  id: string;
  text: string;
  remove: Change;
}

export function chips(p: URLSearchParams): Chip[] {
  const lists = LIST_KEYS.flatMap((key) =>
    values(p, key).filter(Boolean).map((value) => ({
      id: `${key} ${value}`,
      text: `${CHIP_NAMES[key]}: ${label(value)}`,
      remove: (next: URLSearchParams) => toggle(next, key, value, false),
    })));
  const links = LINK_KEYS.filter((key) => p.get(key)).map((key) => {
    const value = p.get(key) ?? "";
    const said = key === "remote" ? (value === "true" ? "yes" : "no") : label(value);
    return { id: key, text: `${CHIP_NAMES[key]}: ${said}`, remove: (next: URLSearchParams) => next.delete(key) };
  });
  const flags = FLAGS.filter(([key]) => p.get(key)).map(([key, answer, name]) => ({
    id: key,
    text: p.get(key) === answer ? name : `Not: ${name}`,
    remove: (next: URLSearchParams) => next.delete(key),
  }));
  return [...lists, ...links, ...flags];
}

/** The rows of one facet. A chosen value outside the top of the list still needs a box to untick. */
export function facetRows(facets: Facets, key: string, chosen: string[]): [string, number | null][] {
  const rows: [string, number | null][] = [...(facets[key] ?? [])];
  for (const value of chosen) if (!rows.some(([v]) => v === value)) rows.push([value, null]);
  return rows;
}
