// A tracker in words, as a search, and from the form.

import { count } from "../lib/text.ts";
import type { Tracker, TrackerFields } from "../lib/types.ts";
import { label } from "./format.ts";
import { values } from "./search.ts";

export interface TrackerForm {
  role_keywords: string;
  skills: string;
  company: string;
  location: string;
  job_type: string;
  min_salary: string;
  remote: boolean;
}

export const blankForm: TrackerForm = {
  role_keywords: "", skills: "", company: "", location: "", job_type: "", min_salary: "", remote: false,
};

export function describe(tracker: Tracker): string {
  return [
    tracker.role_keywords.join(" or "),
    tracker.company && `at ${tracker.company}`,
    tracker.location && `in ${tracker.location}`,
    tracker.skills.length > 0 && `asks for ${tracker.skills.join(", ")}`,
    tracker.job_type && label(tracker.job_type),
    tracker.experience_level,
    tracker.min_salary !== null && `from ₹${count(tracker.min_salary)} a year`,
    tracker.remote !== null && (tracker.remote ? "Remote" : "Not remote"),
  ].filter(Boolean).join(", ");
}

/** The tracker's fields as search parameters. */
export function toSearch(tracker: Tracker): URLSearchParams {
  const p = new URLSearchParams();
  // shortcut: search wants every word of `q`, a tracker any one phrase, so only the first is run.
  if (tracker.role_keywords[0]) p.set("q", tracker.role_keywords[0]);
  for (const key of ["company", "location", "job_type", "experience_level", "min_salary", "remote"] as const) {
    const value = tracker[key];
    if (value !== null && value !== "") p.set(key, String(value));
  }
  for (const skill of tracker.skills) p.append("skills_all", skill);
  return p;
}

/** The form for the search on screen. */
export function formFrom(p: URLSearchParams): TrackerForm {
  return {
    role_keywords: p.get("q") ?? "",
    skills: values(p, "skills_all").join(", "),
    company: p.get("company") ?? "",
    location: p.get("city") ?? p.get("location") ?? "",
    job_type: p.get("job_type") ?? "",
    min_salary: p.get("min_salary") ?? "",
    remote: p.get("remote") === "true" || p.getAll("work_mode").includes("remote"),
  };
}

const words = (text: string) => text.split(",").map((w) => w.trim()).filter(Boolean);

/** Only what was filled in; an empty object when nothing was. */
export function toFields(form: TrackerForm): TrackerFields {
  const role_keywords = words(form.role_keywords);
  const skills = words(form.skills);
  const company = form.company.trim();
  const location = form.location.trim();
  return {
    ...(role_keywords.length > 0 && { role_keywords }),
    ...(company && { company }),
    ...(location && { location }),
    ...(skills.length > 0 && { skills }),
    ...(form.job_type && { job_type: form.job_type }),
    ...(form.min_salary && { min_salary: Number(form.min_salary) }),
    ...(form.remote && { remote: true }),
  };
}
