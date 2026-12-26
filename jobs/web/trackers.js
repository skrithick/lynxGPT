// The trackers panel: what a person wants to be mailed about, and when the next mail goes out.

import { ago, count, day, el } from "/ui/dom.js";
import { request } from "/ui/session.js";
import { label, PAY_STEPS, sayPay, setPay } from "./format.js";

const $ = (selector) => document.querySelector(selector);
const panel = $("#trackers");
const form = $("#tracker-form");
const list = $("#tracker-list");
const box = list.parentElement; // the part that scrolls
const words = (text) => text.split(",").map((w) => w.trim()).filter(Boolean);

function report(text) {
  $("#tracker-problem").textContent = text;
  $("#tracker-problem").hidden = !text;
}

function explain(error) {
  if (error.status) return `The server could not do this: ${error.message}.`;
  return error.name === "TimeoutError" ? "The server took too long to answer." : "Could not reach the server.";
}

/** Runs one call; a failure is shown, and gives undefined. */
async function call(path, options = {}) {
  report("");
  try {
    return await request(`jobs/${path}`, { ...options, signal: AbortSignal.timeout(15000) });
  } catch (error) {
    report(explain(error));
    return undefined;
  }
}

function describe(tracker) {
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

let apply = () => {}; // shows the search a tracker stands for

/** The tracker's fields as search parameters. */
function search(tracker) {
  const p = new URLSearchParams();
  // shortcut: search wants every word of `q`, a tracker any one phrase, so only the first is run.
  if (tracker.role_keywords.length) p.set("q", tracker.role_keywords[0]);
  for (const key of ["company", "location", "job_type", "experience_level", "min_salary", "remote"]) {
    if (tracker[key] !== null && tracker[key] !== "") p.set(key, tracker[key]);
  }
  for (const skill of tracker.skills) p.append("skills_all", skill);
  return p;
}

function row(tracker) {
  const name = describe(tracker);
  const mails = el("input", { type: "checkbox", role: "switch", "aria-label": `Email me: ${name}` });
  mails.checked = tracker.active && tracker.email_enabled;
  mails.addEventListener("change", async () => {
    const on = mails.checked;
    // Off stops the mail only: the tracker still notifies on the website, unless it was paused.
    const paused = !tracker.active && { active: true, inapp_enabled: false };
    const body = { ...(on && paused), email_enabled: on };
    if (await call(`trackers/${tracker.id}`, { method: "PATCH", body })) loadStatus();
    else mails.checked = !on;
  });
  const remove = el("button", { type: "button", class: "danger", "aria-label": `Delete: ${name}` }, "Delete");
  remove.addEventListener("click", async () => {
    remove.disabled = true;
    if (await call(`trackers/${tracker.id}`, { method: "DELETE" }) === undefined) {
      remove.disabled = false;
      return;
    }
    $("#tracker-message").textContent = "Tracker deleted.";
    await load();
    $("#trackers-title").focus();
  });
  const run = el("button", { type: "button", "aria-label": `Run: ${name}` }, "Run");
  run.addEventListener("click", () => {
    panel.close();
    apply(search(tracker));
  });
  return el("li", { class: "tracker" },
    el("p", null, name),
    el("div", { class: "row-actions" }, run, el("label", { class: "check" }, mails, el("span", null, "Email me")), remove));
}

async function load() {
  const trackers = await call("trackers");
  if (!trackers) return;
  list.replaceChildren(...trackers.map(row));
  $("#tracker-empty").hidden = trackers.length > 0;
  loadStatus();
}

async function loadStatus() {
  const status = await call("notifications/status");
  if (!status) return;
  const last = status.last_digest;
  $("#tracker-status").textContent = [
    !status.email_enabled ? "This server sends no email yet; trackers are kept."
      : status.next_digest_at ? `Next email: ${day(status.next_digest_at)}, if there is something new.`
        : "No tracker sends email.",
    last && last.status === "sent" ? `Last email ${ago(last.created_at)}, with ${count(last.job_count)} jobs.` : "",
    last && last.status === "failed" ? "The last email could not be sent; it is tried again." : "",
  ].filter(Boolean).join(" ");
}

/** Fills the form from the search on screen, given as its URL parameters. */
function fill(p) {
  form.reset();
  const set = (name, value) => {
    if (value) form.elements[name].value = value;
  };
  set("role_keywords", p.get("q"));
  set("company", p.get("company"));
  set("location", p.get("city") ?? p.get("location"));
  set("skills", p.getAll("skills_all").join(", "));
  set("job_type", p.get("job_type"));
  setPay(form.elements.min_salary, p.get("min_salary") ?? "");
  form.elements.remote.checked = p.get("remote") === "true" || p.getAll("work_mode").includes("remote");
}

form.elements.min_salary.addEventListener("input", (e) => sayPay(e.target, PAY_STEPS[e.target.value]));
form.addEventListener("reset", () => setPay(form.elements.min_salary, ""));

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const { role_keywords, company, location, skills, job_type, min_salary, remote } = form.elements;
  const body = {
    ...(words(role_keywords.value).length > 0 && { role_keywords: words(role_keywords.value) }),
    ...(company.value.trim() && { company: company.value.trim() }),
    ...(location.value.trim() && { location: location.value.trim() }),
    ...(words(skills.value).length > 0 && { skills: words(skills.value) }),
    ...(job_type.value && { job_type: job_type.value }),
    ...(PAY_STEPS[min_salary.value] && { min_salary: Number(PAY_STEPS[min_salary.value]) }),
    ...(remote.checked && { remote: true }),
  };
  if (!Object.keys(body).length) {
    report("Fill in at least one field.");
    role_keywords.focus();
    return;
  }
  const button = $("#tracker-save");
  button.disabled = true;
  const made = await call("trackers", { method: "POST", body });
  button.disabled = false;
  if (!made) return;
  form.reset();
  $("#tracker-message").textContent = "Tracker saved.";
  await load();
  $("#trackers-title").focus();
  box.scrollTop = 0; // to the message and the new tracker
});

export function openTrackers(p, run, { saving = false } = {}) {
  apply = run;
  report("");
  $("#tracker-message").textContent = "";
  fill(p);
  panel.showModal();
  if (saving) $("#tracker-save").focus();
  else {
    $("#trackers-title").focus();
    box.scrollTop = 0; // the browser keeps where it was last
  }
  load();
}

/** Forgets what belongs to the person who has signed out. */
export function closeTrackers() {
  panel.close();
  form.reset();
  list.replaceChildren();
  $("#tracker-status").textContent = "";
}

panel.addEventListener("click", (e) => {
  if (e.target === panel || e.target.closest("[data-close]")) panel.close();
});
