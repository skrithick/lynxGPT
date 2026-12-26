// Turns the API's values into words.

import type { Job } from "../lib/types.ts";
import { ago } from "../lib/text.ts";

const LABELS: Record<string, string> = {
  full_time: "Full-time", part_time: "Part-time", contract: "Contract",
  internship: "Internship", temporary: "Temporary",
  onsite: "On-site", hybrid: "Hybrid", remote: "Remote",
  school: "10th or 12th", diploma: "Diploma or ITI", bachelors: "Bachelor's", masters: "Master's",
  phd: "PhD", day: "Day", evening: "Evening", night: "Night", rotating: "Rotating",
};

export const label = (value: string): string => (Object.hasOwn(LABELS, value) ? LABELS[value]! : value);

const known = (v: number | null | undefined): number | null =>
  typeof v === "number" && Number.isFinite(v) ? v : null;
const short = (n: number) => n.toLocaleString("en-IN", { maximumFractionDigits: 2 });

function range(min: number | null, max: number | null, one: (n: number) => string): string {
  if (min !== null && max !== null) return min === max ? one(min) : `${one(min)}–${one(max)}`;
  return min !== null ? `From ${one(min)}` : `Up to ${one(max ?? 0)}`;
}

const rupees = (text: string) => text.replace(/^(From |Up to )?/, "$1₹");

type Pay = Pick<Job, "salary_text" | "salary_min" | "salary_max" | "salary_currency" | "salary_period">;

/** The server's salary_text when it sent one, otherwise the same from the numbers. */
export function salary(job: Pay): string {
  if (job.salary_text) return job.salary_text;
  const min = known(job.salary_min);
  const max = known(job.salary_max);
  const low = min ?? max;
  const top = max ?? min;
  if (low === null || top === null) return "";
  const code = (job.salary_currency || "INR").toUpperCase();
  const period = (job.salary_period || "year").toLowerCase();
  const per = period === "year" ? "" : ` a ${period}`;
  if (code === "INR") {
    if (period !== "year") return rupees(range(min, max, short)) + per;
    if (low < 100_000) return `${rupees(range(min, max, short))} a year`;
    if (low >= 1e7) return `${rupees(range(min, max, (n) => short(n / 1e7)))} Cr`;
    if (top >= 1e7) return `₹${short(low / 1e5)} LPA–${short(top / 1e7)} Cr`;
    return `${rupees(range(min, max, (n) => short(n / 1e5)))} LPA`;
  }
  try {
    const money = new Intl.NumberFormat("en", {
      style: "currency", currency: code, notation: "compact", maximumFractionDigits: 1,
    });
    return range(min, max, (n) => money.format(n)) + (per || " a year");
  } catch {
    return `${code} ${range(min, max, short)}${per}`; // not a currency code Intl knows
  }
}

export function experience(job: Pick<Job, "experience_min" | "experience_max">): string {
  const min = known(job.experience_min);
  const max = known(job.experience_max);
  const years = (n: number) => (n === 1 ? "yr" : "yrs");
  if (min !== null && max !== null) return min === max ? `${min} ${years(min)}` : `${min}–${max} yrs`;
  if (min !== null) return `${min}+ yrs`;
  return max !== null ? `Up to ${max} ${years(max)}` : "";
}

/** "2027-01-20" as "20 Jan 2027". It is a day, not a moment, so no time zone may move it. */
export const dateOnly = (iso: string): string =>
  new Date(iso).toLocaleDateString("en-IN", { dateStyle: "medium", timeZone: "UTC" });

/** The site names a day, not an hour, and sometimes only "30+ days ago". */
export function posted(job: Pick<Job, "posted_at" | "posted_or_older" | "first_seen_at">): string {
  if (!job.posted_at) return job.first_seen_at ? `Found ${ago(job.first_seen_at)}` : "";
  const days = Math.floor((Date.now() - Date.parse(job.posted_at)) / 864e5);
  if (days < 1) return "Posted today";
  return job.posted_or_older ? `Posted ${days}+ days ago` : `Posted ${ago(job.posted_at)}`;
}

/** The first three of the places, which the server joins with "; ". */
export function places(job: Pick<Job, "location">): string {
  const all = (job.location || "").split("; ");
  return all.slice(0, 3).join("; ") + (all.length > 3 ? ` +${all.length - 3} more` : "");
}

export function workMode(job: Job): string {
  return job.work_mode ? label(job.work_mode) : job.remote ? "Remote" : "";
}

/** Two letters that stand in for a logo, and one of four tints, so that a list is easier to scan. */
export function initials(company: string): { text: string; tint: number } {
  const words = company.match(/[\p{L}\p{N}]+/gu) ?? ["?"];
  const [first = "?", second] = words;
  const text = second ? [...first][0]! + [...second][0]! : [...first].slice(0, 2).join("");
  const tint = [...company].reduce((n, c) => (n + c.codePointAt(0)!) % 4, 0);
  return { text: text.toUpperCase(), tint };
}
