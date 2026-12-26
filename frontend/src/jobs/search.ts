// The search in the address: its parameters, and what they are called.

import type { Facets } from "../lib/types.ts";
import { label, salary } from "./format.ts";

export const LIMIT = 20;

/** Filters that may have several values. */
export const LIST_KEYS = [
  "city", "company", "category", "skills_all", "job_type", "work_mode",
  "level", "industry", "degree", "branch", "grad_year", "shift", "benefits",
] as const;

type Options = readonly (readonly [value: string, text: string])[];

/** Where the pay slider stops, in rupees a year: close together where most pay is. "" is any pay. */
export const PAY_STEPS: readonly string[] = [
  "", ...[2, 3, 4, 5, 6, 8, 10, 12, 15, 18, 20, 25, 30, 40, 50, 75, 100].map((lakh) => String(lakh * 100_000)),
];

/** The step nearest to an amount: a shared link may carry any. */
export function payStep(value: string): number {
  const off = PAY_STEPS.map((step) => Math.abs(Number(step) - (Number(value) || 0)));
  return off.indexOf(Math.min(...off));
}

/** "₹12 LPA or more" */
export function payText(value: string): string {
  const pay = Number(value) || null;
  const said = salary({
    salary_text: null, salary_min: pay, salary_max: pay, salary_currency: "INR", salary_period: "year",
  });
  return said ? `${said} or more` : "Any pay";
}

/** Filters with one value, each a menu: its key, name, text while unset, and options. */
export const SELECTS: readonly { key: string; name: string; unset: string; options: Options }[] = [
  {
    key: "exp", name: "Your experience", unset: "Experience",
    options: [
      ["0", "0 years"], ["1", "1 year"], ["2", "2 years"], ["3", "3 years"],
      ["5", "5 years"], ["8", "8 years"], ["12", "12 years"],
    ],
  },
  {
    key: "posted_days", name: "Posted within", unset: "Any date",
    options: [
      ["1", "Last 24 hours"], ["3", "Last 3 days"], ["7", "Last week"],
      ["14", "Last 2 weeks"], ["30", "Last month"],
    ],
  },
  {
    key: "cgpa", name: "Your CGPA", unset: "CGPA",
    options: [
      ["6", "6 CGPA"], ["6.5", "6.5 CGPA"], ["7", "7 CGPA"],
      ["7.5", "7.5 CGPA"], ["8", "8 CGPA"], ["9", "9 CGPA"],
    ],
  },
  {
    key: "closing_days", name: "Last day to apply", unset: "Closing",
    options: [
      ["3", "Closes in 3 days"], ["7", "Closes in a week"],
      ["14", "Closes in 2 weeks"], ["30", "Closes in a month"],
    ],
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
  ...LIST_KEYS, "fresher", "min_salary", ...SELECTS.map(({ key }) => key), ...FLAGS.map(([key]) => key), ...LINK_KEYS,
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
