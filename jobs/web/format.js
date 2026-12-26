// Turns the API's values into words.

import { ago, day as shownDay } from "/ui/dom.js";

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

/** Anything can stand in a link. */
const isNumber = (value) => value !== "" && !Number.isNaN(Number(value));

const texts = (...steps) => steps.map(String);
const upTo = (last) => Array.from({ length: last + 1 }, (_, n) => n);

/** "week", "3 days": weeks and months where the days make whole ones. */
function span(days, one) {
  const [n, unit] = days % 30 === 0 ? [days / 30, "month"] : days % 7 === 0 ? [days / 7, "week"] : [days, "day"];
  return n === 1 ? `${one}${unit}` : `${n} ${unit}s`;
}

/** The date so many days from now, at most the ten years that the server takes. */
const inDays = (days) =>
  shownDay(new Date(Date.now() + Math.max(-3650, Math.min(Number(days) || 0, 3650)) * 864e5).toISOString());

export const PAY = {
  key: "min_salary", name: "Minimum pay", unset: "Minimum pay",
  steps: ["", ...[2, 3, 4, 5, 6, 8, 10, 12, 15, 18, 20, 25, 30, 40, 50, 75, 100].map((lakh) => String(lakh * 1e5))],
  text: (value) => (Number(value) ? `${salary({ salary_min: value, salary_max: value })} or more` : "Any pay"),
  aside: (value) => `about ₹${(Math.round(value / 12e3) * 1000).toLocaleString("en-IN")} a month`,
  ends: ["Any", "₹1 Cr"],
  note: "Jobs that don't state their pay in rupees are left out once you set this.",
};

/** The filters with a slider, in the order of their buttons. `steps` are where it stops: closer
 * together where most answers are, and "" is any. `note` says what becomes of jobs that don't say. */
export const SLIDERS = [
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
    text: (days) => (!Number(days) ? "Any date" : days === "1" ? "Last 24 hours" : `Last ${span(days, "")}`),
    aside: (days) => `since ${inDays(-days)}`,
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
    text: (days) => (!isNumber(days) ? "Any closing date" : days === "0" ? "Closes today" : days === "1" ? "Closes by tomorrow"
      : `Closes in ${span(days, "a ")}`),
    aside: (days) => `by ${inDays(days)}`,
    ends: ["Tomorrow", "Any"],
    note: "Only jobs that give a last day to apply are shown once you set this.",
  },
];

/** Says a value beside its slider. */
export function say(of, slider, value) {
  const [now, aside] = slider.closest(".step-slider").querySelectorAll("strong, .step-now .stats");
  now.textContent = of.text(value);
  if (aside) aside.textContent = value && of.aside(value);
  slider.setAttribute("aria-valuetext", now.textContent);
}

const still = matchMedia("(prefers-reduced-motion: reduce)");
const glides = new WeakMap(); // a slider: its glide under way

/** Moves a slider's thumb to a step: gliding, if it can be seen. */
function glide(slider, step) {
  cancelAnimationFrame(glides.get(slider));
  const from = Number(slider.value);
  const started = performance.now();
  const move = (now) => {
    const left = Math.max(0, 1 - Math.max(0, now - started) / 220);
    slider.step = left ? "any" : "1"; // the arrow keys go by whole steps
    slider.value = step + (from - step) * left ** 3;
    if (left) glides.set(slider, requestAnimationFrame(move));
  };
  move(still.matches || !slider.offsetParent || from === step ? Infinity : started);
}

/** Has a slider say its step on the way: the thumb goes where the finger goes. `done` gets the value
 * when it is let go, and has to `put` it, which settles the thumb on the step. */
export function follow(of, slider, done) {
  const value = () => of.steps[Math.round(slider.value)];
  for (const [type, step] of [["pointerdown", "any"], ["keydown", "1"]]) {
    slider.addEventListener(type, () => {
      cancelAnimationFrame(glides.get(slider));
      slider.step = step;
    });
  }
  slider.addEventListener("input", () => say(of, slider, value()));
  slider.addEventListener("change", () => done(value()));
}

/** Puts a slider at the step nearest to a value: a shared link may carry any. */
export function put(of, slider, value) {
  const off = of.steps.map((step) => (step ? Math.abs(step - value) : Infinity));
  slider.max = of.steps.length - 1;
  glide(slider, isNumber(value) ? off.indexOf(Math.min(...off)) : of.steps.indexOf(""));
  say(of, slider, value);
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
