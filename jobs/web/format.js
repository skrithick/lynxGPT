// Turns the API's values into words.

import { ago } from "/ui/dom.js";

const LABELS = {
  full_time: "Full-time", part_time: "Part-time", contract: "Contract",
  internship: "Internship", temporary: "Temporary",
  onsite: "On-site", hybrid: "Hybrid", remote: "Remote",
  school: "10th or 12th", diploma: "Diploma or ITI", bachelors: "Bachelor's", masters: "Master's",
  phd: "PhD", day: "Day", evening: "Evening", night: "Night", rotating: "Rotating",
};

export const label = (value) => LABELS[value] ?? String(value);

const num = (v) => (v === null || v === undefined || v === "" || !Number.isFinite(+v) ? null : +v);
const short = (n) => n.toLocaleString("en-IN", { maximumFractionDigits: 2 });

function range(min, max, one) {
  if (min !== null && max !== null) return min === max ? one(min) : `${one(min)}–${one(max)}`;
  return min !== null ? `From ${one(min)}` : `Up to ${one(max)}`;
}

const rupees = (text) => text.replace(/^(From |Up to )?/, "$1₹");

/** Where the pay sliders stop, in rupees a year: close together where most pay is. "" is any pay. */
export const PAY_STEPS = ["", ...[2, 3, 4, 5, 6, 8, 10, 12, 15, 18, 20, 25, 30, 40, 50, 75, 100].map((n) => String(n * 1e5))];

/** "₹12 LPA or more" */
export function payText(value) {
  const pay = Number(value) || null;
  return pay ? `${salary({ salary_min: pay, salary_max: pay })} or more` : "Any pay";
}

/** Says an amount beside its slider. */
export function sayPay(slider, value) {
  const [now, month] = slider.closest(".pay-slider").querySelectorAll("strong, .pay-now .stats");
  now.textContent = payText(value);
  month.textContent = Number(value)
    ? `about ₹${(Math.round(value / 12e3) * 1000).toLocaleString("en-IN")} a month` : "";
  slider.setAttribute("aria-valuetext", now.textContent);
}

/** Puts a slider at the step nearest to an amount: a shared link may carry any. */
export function setPay(slider, value) {
  const off = PAY_STEPS.map((step) => Math.abs(step - (Number(value) || 0)));
  slider.value = off.indexOf(Math.min(...off));
  sayPay(slider, value);
}

/** The server's salary_text when it sent one, otherwise the same from the numbers. */
export function salary(job) {
  if (job?.salary_text) return String(job.salary_text);
  const min = num(job?.salary_min), max = num(job?.salary_max);
  if (min === null && max === null) return "";
  const code = String(job.salary_currency || "INR").toUpperCase();
  const period = String(job.salary_period || "year").toLowerCase();
  const per = period === "year" ? "" : ` a ${period}`;
  if (code === "INR") {
    const low = min ?? max, top = max ?? min;
    if (period !== "year") return rupees(range(min, max, short)) + per;
    if (low < 100000) return `${rupees(range(min, max, short))} a year`;
    if (low >= 1e7) return `${rupees(range(min, max, (n) => short(n / 1e7)))} Cr`;
    if (top >= 1e7 && min !== null && max !== null) {
      return `₹${short(min / 1e5)} LPA–${short(max / 1e7)} Cr`;
    }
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

export function experience(job) {
  const min = num(job?.experience_min), max = num(job?.experience_max);
  if (min === null && max === null) return "";
  const years = (n) => (n === 1 ? "yr" : "yrs");
  if (min !== null && max !== null) {
    return min === max ? `${min} ${years(min)}` : `${min}–${max} yrs`;
  }
  return min !== null ? `${min}+ yrs` : `Up to ${max} ${years(max)}`;
}

/** "2027-01-20" as "20 Jan 2027". It is a day, not a moment, so no time zone may move it. */
export const day = (iso) => new Date(iso).toLocaleDateString("en-IN", { dateStyle: "medium", timeZone: "UTC" });

/** The site names a day, not an hour, and sometimes only "30+ days ago". */
export function posted(job) {
  if (!job.posted_at) return job.first_seen_at ? `Found ${ago(job.first_seen_at)}` : "";
  const days = Math.floor((Date.now() - Date.parse(job.posted_at)) / 864e5);
  if (days < 1) return "Posted today";
  return job.posted_or_older ? `Posted ${days}+ days ago` : `Posted ${ago(job.posted_at)}`;
}

export function places(job) {
  const all = (job.location || "").split("; ");
  return all.slice(0, 3).join("; ") + (all.length > 3 ? ` +${all.length - 3} more` : "");
}
