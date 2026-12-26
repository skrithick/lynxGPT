import { ago, count, el, icon, markdown, webUrl } from "/ui/dom.js";
import { request, signedIn, startSession } from "/ui/session.js";
import { day, experience, follow, label, places, posted, put, salary, SLIDERS } from "./format.js";
import { closeTrackers, openTrackers } from "./trackers.js";

const $ = (selector) => document.querySelector(selector);
const DEBOUNCE_MS = 150;
const LIMIT = 20;
const LIST_KEYS = [
  "city", "company", "category", "skills_all", "job_type", "work_mode",
  "level", "industry", "degree", "branch", "grad_year", "shift", "benefits",
];
// Yes-or-no filters, with the one answer that is worth a box.
const FLAGS = [
  ["salary_shown", "true", "Pay is shown"], ["relocation", "true", "Relocation help"],
  ["travel", "false", "No travel"], ["walk_in", "true", "Walk-in interview"],
  ["women", "true", "For women"],
];
// These have no control here; a shared link may carry them, so they show as chips.
const LINK_KEYS = ["location", "remote", "experience_level", "country", "posted_after", "site"];
const VALUE_KEYS = ["fresher", ...SLIDERS.map(({ key }) => key), ...FLAGS.map(([key]) => key), ...LINK_KEYS];
const FACETS = [
  ["city", "Location"], ["work_mode", "Work mode"], ["job_type", "Job type"],
  ["level", "Level"], ["category", "Category"], ["industry", "Industry"], ["company", "Company"],
  ["degree", "Degree asked for"], ["branch", "Branch"], ["grad_year", "Passing-out year"],
  ["shift", "Shift"], ["benefits", "Benefits"],
];
const HOME_TITLE = document.title;

const input = $("#q");
const results = $("#results");
const panel = $("#panel");
const sheet = $("#filter-sheet");
const trackers = $("#trackers");
const popover = $("#popover");
const addFilter = $("#add-filter");
const split = $("#split");
const phone = matchMedia("(max-width: 800px)");
const wide = matchMedia("(min-width: 1001px)"); // the open job stands beside the list, not over it

const params = () => new URLSearchParams(location.search);
const href = (p) => (String(p) ? `?${p}` : location.pathname);
// skills_all may also arrive comma-separated.
const values = (p, key) =>
  key === "skills_all" ? p.getAll(key).flatMap((v) => v.split(",")).filter(Boolean) : p.getAll(key);

let facets = {};
let facetKey = null; // the filters `facets` were counted for
let shownKey = null; // the search on screen, or being fetched
let searching = false;
let jobIds = [];

/* ---------- Requests ---------- */

const running = {};
let busy = 0;

/** GET JSON; a newer call on the same channel cancels this one, which then resolves to null. */
async function get(channel, path) {
  running[channel]?.abort();
  const ctl = (running[channel] = new AbortController());
  document.body.classList.toggle("loading", ++busy > 0);
  try {
    const data = await request(path, { signal: AbortSignal.any([ctl.signal, AbortSignal.timeout(15000)]) });
    return ctl.signal.aborted ? null : data;
  } catch (error) {
    if (ctl.signal.aborted) return null;
    throw error;
  } finally {
    document.body.classList.toggle("loading", --busy > 0);
  }
}

function explain(error) {
  if (!navigator.onLine) return "You are offline. Results will refresh when the connection returns.";
  if (error.name === "TimeoutError") return "The server took too long to answer.";
  if (error.status) return `The server could not answer (${error.status}: ${error.message}).`;
  return "Could not reach the server.";
}

function retryButton(action) {
  const button = el("button", { type: "button" }, "Try again");
  button.addEventListener("click", action);
  return button;
}

/* ---------- URL state ---------- */

let typing = false; // one history entry per spell of typing, not per keystroke

function go(change, { replace = false, keepOffset = false, fromInput = false } = {}) {
  const p = params();
  change(p);
  if (!keepOffset) p.delete("offset");
  if (wide.matches) p.delete("job"); // the first of the new results takes its place
  if (!fromInput) typing = false;
  if (String(p) !== String(params())) {
    history[replace ? "replaceState" : "pushState"](replace ? history.state : null, "", href(p));
  }
  render({ fromInput });
}

function set(p, key, value) {
  if (value) p.set(key, value);
  else p.delete(key);
}

function toggle(p, key, value, on) {
  const rest = values(p, key).filter((v) => v !== value);
  p.delete(key);
  for (const v of on ? [...rest, value] : rest) p.append(key, v);
}

function clearFilters(p) {
  for (const key of [...LIST_KEYS, ...VALUE_KEYS]) p.delete(key);
}

function render({ fromInput = false } = {}) {
  if (!signedIn()) return; // the address stays, for when somebody signs in
  const p = params();
  if (!fromInput) {
    clearTimeout(typingTimer);
    input.value = p.get("q") ?? "";
    closeSuggestions();
  }
  $("#fresher").setAttribute("aria-pressed", String(p.get("fresher") === "true"));
  const sort = $("#sort");
  const order = p.get("sort") ?? "";
  // A value from a shared link that is not one of the options still has to show.
  if (order && ![...sort.options].some((o) => o.value === order)) sort.append(el("option", { value: order }, order));
  if (sort.value !== order) sort.value = order;
  for (const of of SLIDERS) {
    const value = p.get(of.key) ?? "";
    put(of, $(`#${of.key}`), value);
    $(`#${of.key}-pill span`).textContent = value ? of.text(value) : of.unset;
    $(`#${of.key}-pill`).classList.toggle("selected", Boolean(value));
  }
  renderChips(p);
  renderFacets();
  search();
  showJob(p.get("job"));
}

/* ---------- Results ---------- */

async function search(force = false) {
  const p = params();
  p.delete("job");
  p.set("limit", LIMIT);
  const key = String(p);
  if (key === shownKey && !force) return;
  shownKey = key;
  searching = true;
  const filters = new URLSearchParams(p);
  filters.delete("offset");
  filters.delete("sort");
  const offset = Number(p.get("offset")) || 0;
  // Facets only come with offset 0, so a link to a later page asks for them separately.
  if (offset > 0 && facetKey !== String(filters)) loadFacets(filters);
  else running.facets?.abort();
  let data;
  try {
    data = await get("search", `jobs?${key}`);
  } catch (error) {
    shownKey = null;
    searching = false;
    const problem = $("#problem");
    problem.replaceChildren(el("span", null, explain(error)), retryButton(() => search(true)));
    problem.hidden = false;
    return;
  }
  if (!data) return;
  searching = false;
  $("#problem").hidden = true;
  if (data.facets) showFacets(data.facets, filters);
  renderResults(data, p);
}

function showFacets(next, filters) {
  facets = next;
  facetKey = String(filters);
  renderFacets();
}

async function loadFacets(filters) {
  const p = new URLSearchParams(filters);
  p.set("limit", 1);
  try {
    const data = await get("facets", `jobs?${p}`);
    if (data?.facets) showFacets(data.facets, filters);
  } catch {
    // the search request reports the failure
  }
}

/** A tile with the company's initials. Four tints, so that a list is easier to scan. */
function initials(company) {
  const words = String(company || "?").match(/[\p{L}\p{N}]+/gu) ?? ["?"];
  const tint = [...String(company)].reduce((n, c) => (n + c.codePointAt(0)) % 4, 0);
  const text = words.length > 1 ? words[0][0] + words[1][0] : words[0].slice(0, 2);
  return el("span", { class: `initials tint${tint}`, "aria-hidden": "true" }, text.toUpperCase());
}

function card(job) {
  const pay = salary(job);
  const level = job.fresher ? "Fresher" : experience(job);
  const mode = job.work_mode ? label(job.work_mode) : job.remote ? "Remote" : "";
  return el("li", { class: "job" },
    initials(job.company),
    el("div", null,
      el("a", { class: "title", href: jobHref(job.id), "data-job": job.id }, job.title || "Untitled role"),
      el("p", { class: "company" }, job.company),
      el("p", { class: "where" }, el("span", null, places(job)), el("span", { class: "when" }, posted(job))),
      el("p", { class: "meta" },
        pay && el("span", { class: "pay" }, pay),
        level && el("span", { class: "tag neutral" }, level),
        mode && el("span", { class: "tag neutral" }, mode))));
}

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // Plain http has no clipboard API.
    const box = el("textarea", { class: "sr" });
    box.value = text;
    document.body.append(box);
    box.select();
    const done = document.execCommand("copy");
    box.remove();
    return done;
  }
}

function renderResults(data, p) {
  const jobs = Array.isArray(data.items) ? data.items : [];
  const total = data.total ?? jobs.length;
  const q = p.get("q") ?? "";
  const focused = results.contains(document.activeElement) ? document.activeElement.dataset.job : null;
  jobIds = jobs.map((j) => String(j.id));
  results.replaceChildren(...jobs.map(card));
  results.hidden = !jobs.length;
  split.classList.toggle("none", !jobs.length);
  if (focused) linkFor(focused)?.focus();

  const heading = `${count(total)} ${total === 1 ? "job" : "jobs"}`;
  $("#results-heading").textContent = heading;
  $("#show-results").textContent = `Show ${heading}`;
  $("#status").textContent = heading + (data.corrected ? `, showing results for ${data.corrected}` : "");

  const corrected = $("#corrected");
  corrected.hidden = !data.corrected;
  if (data.corrected) {
    corrected.replaceChildren(
      "Showing results for ", el("strong", null, data.corrected),
      q ? ` instead of “${q}”.` : ".");
  }

  const limit = data.limit || LIMIT;
  const offset = data.offset ?? (Number(p.get("offset")) || 0);
  const page = Math.floor(offset / limit) + 1;
  const pages = Math.max(1, Math.ceil(total / limit));

  const empty = $("#empty");
  empty.hidden = jobs.length > 0;
  if (!jobs.length) {
    const filtered = [...LIST_KEYS, ...VALUE_KEYS].some((k) => p.has(k));
    const reset = el("button", { type: "button" },
      total ? "Go to the first page" : filtered ? "Clear all filters" : "Show all jobs");
    reset.hidden = !total && !filtered && !q;
    reset.addEventListener("click", () =>
      go((next) => {
        if (total) return;
        if (filtered) clearFilters(next);
        else next.delete("q");
      }));
    empty.replaceChildren(
      el("h2", null, total ? "No jobs on this page" : "No matching jobs"),
      el("p", null, total ? "The list is shorter than this link expects."
        : filtered ? "Try removing a filter or two."
          : q ? "Check the spelling or try a broader word." : "Nothing has been collected yet."),
      reset);
  }

  const pager = $("#pager");
  pager.hidden = pages < 2 || !jobs.length;
  const turn = (to, text, name) => {
    const button = el("button", { type: "button", disabled: to < 1 || to > pages },
      name === "left" && icon(name), text, name === "right" && icon(name));
    button.addEventListener("click", () => {
      go((next) => set(next, "offset", to > 1 ? String((to - 1) * limit) : ""), { keepOffset: true });
      scrollTo({ top: 0 });
      $("#list").scrollTop = 0;
      $("#results-heading").focus({ preventScroll: true });
    });
    return button;
  };
  pager.replaceChildren(
    turn(page - 1, "Previous", "left"),
    el("span", null, `Page ${count(page)} of ${count(pages)}`),
    turn(page + 1, "Next", "right"));
  if (wide.matches) showJob(params().get("job"));
}

/* ---------- Filters ---------- */

const CHIP_NAMES = {
  city: "Location", company: "Company", category: "Category", skills_all: "Skill", job_type: "Type",
  work_mode: "Work mode", location: "Location", remote: "Remote", experience_level: "Level",
  country: "Country", posted_after: "Posted after", site: "Board", level: "Level",
  industry: "Industry", degree: "Degree", branch: "Branch", grad_year: "Passing out",
  shift: "Shift", benefits: "Benefit",
};

function chipText(key, value) {
  if (key === "remote") return value === "true" ? "yes" : "no";
  return label(value);
}

function renderChips(p) {
  const chips = [];
  const chip = (key, value, remove, full = `${CHIP_NAMES[key]}: ${chipText(key, value)}`) => {
    if (!value) return;
    const button = el("button", { type: "button", class: "pill selected", "aria-label": `Remove filter ${full}` },
      el("span", null, full), icon("close"));
    button.addEventListener("click", () => {
      go(remove);
      ($("#chips button") ?? addFilter).focus();
    });
    chips.push(el("li", null, button));
  };
  for (const key of LIST_KEYS) {
    for (const value of values(p, key)) chip(key, value, (next) => toggle(next, key, value, false));
  }
  for (const key of LINK_KEYS) {
    if (p.has(key)) chip(key, p.get(key), (next) => next.delete(key));
  }
  for (const [key, answer, name] of FLAGS) {
    if (!p.has(key)) continue;
    const full = p.get(key) === answer ? name : `Not: ${name}`;
    chip(key, p.get(key), (next) => next.delete(key), full);
  }
  $("#chips").replaceChildren(...chips);
  $("#chips").hidden = !chips.length;
  $("#clear-filters").hidden = ![...LIST_KEYS, ...VALUE_KEYS].some((key) => p.has(key));
}

/** The key points first and the full text behind them; without points, the text. */
function description(job) {
  const lists = [["What you will do", job.key_duties], ["What you need", job.key_needs]]
    .filter(([, points]) => points?.length);
  const text = job.description ? markdown(job.description)
    : el("p", null, job.summary || "No description was published. See the original posting.");
  if (!lists.length) return el("div", { class: "description prose" }, text);
  return el("div", { class: "description" },
    el("div", { class: "prose" },
      job.summary && el("p", null, job.summary),
      lists.flatMap(([title, points]) => [el("h3", null, title), el("ul", null, points.map((point) => el("li", null, point)))])),
    job.description ? el("details", { class: "full-text" },
      el("summary", null, "Full description"), el("div", { class: "prose" }, text))
      : el("p", { class: "muted" }, "This is a summary. The original posting has the full text."));
}

function renderFacets() {
  const p = params();
  const box = $("#facets");
  const focused = box.contains(document.activeElement) ? document.activeElement.dataset.facet : null;
  const flags = FLAGS.flatMap(([key, answer, name]) => {
    const [, n] = (facets[key] ?? []).find(([v]) => v === answer) ?? [];
    const on = p.get(key) === answer;
    if (!n && !on) return [];
    const check = el("input", { type: "checkbox", "data-facet": key });
    check.checked = on;
    check.addEventListener("change", () => go((next) => set(next, key, check.checked && answer)));
    return el("label", { class: "check" }, check, el("span", null, name),
      n && el("span", { class: "n" }, count(n)));
  });
  const also = flags.length ? el("fieldset", null, el("legend", null, "Also"), flags) : "";
  box.replaceChildren(...FACETS.map(([key, title]) => {
    const selected = p.getAll(key);
    const rows = Array.isArray(facets[key]) ? [...facets[key]] : [];
    // A chosen value outside the top of the list still needs a box to untick.
    for (const value of selected) if (!rows.some(([v]) => v === value)) rows.push([value, null]);
    if (!rows.length) return "";
    return el("fieldset", null,
      el("legend", null, title),
      rows.map(([value, n]) => {
        const check = el("input", { type: "checkbox", "data-facet": `${key}\n${value}` });
        check.checked = selected.includes(value);
        check.addEventListener("change", () => go((next) => toggle(next, key, value, check.checked)));
        return el("label", { class: "check" }, check,
          el("span", null, label(value)),
          n !== null && el("span", { class: "n" }, count(n)));
      }));
  }).concat(also).filter(Boolean));
  if (focused) [...box.querySelectorAll("input")].find((i) => i.dataset.facet === focused)?.focus();
  const chosen = p.getAll("city");
  $("#add-city").replaceChildren(
    el("option", { value: "" }, chosen.length ? "Another location" : "Location"),
    ...(facets.city ?? []).filter(([city]) => !chosen.includes(city))
      .map(([city, n]) => el("option", { value: city }, `${city} (${count(n)})`)));
  $("#add-city").classList.toggle("selected", chosen.length > 0);
}

$("#fresher").addEventListener("click", () =>
  go((p) => set(p, "fresher", p.get("fresher") === "true" ? "" : "true")));
$("#add-city").addEventListener("change", (e) => go((p) => toggle(p, "city", e.target.value, true)));
$("#sort").addEventListener("change", (e) => go((p) => set(p, "sort", e.target.value)));

/** The slider behind a pill. It says its value on the way, and searches when it is let go. */
function sliderFilter(of) {
  const slider = el("input", { type: "range", class: "step-range", id: of.key, "aria-label": of.name });
  const pill = el("button", { type: "button", id: `${of.key}-pill`, class: "pill", popovertarget: `${of.key}-menu` },
    el("span", null, of.unset), icon("chevron"));
  const menu = el("div", { id: `${of.key}-menu`, class: "step-menu", popover: true, role: "dialog", "aria-label": of.name },
    el("div", { class: "step-slider" },
      el("p", { class: "step-now" }, el("strong"), of.aside && el("span", { class: "stats" })),
      slider,
      el("p", { class: "step-ends stats", "aria-hidden": "true" }, of.ends.map((end) => el("span", null, end)))),
    el("p", { class: "stats" }, of.note));
  follow(of, slider, (value) => go((p) => set(p, of.key, value)));
  menu.addEventListener("toggle", (e) => {
    if (e.newState !== "open") return;
    const at = pill.getBoundingClientRect();
    menu.style.top = `${at.bottom + 6}px`;
    menu.style.left = `${Math.max(16, Math.min(at.left, innerWidth - menu.offsetWidth - 16))}px`;
    slider.focus();
  });
  return [pill, menu];
}
addFilter.before(...SLIDERS.flatMap(sliderFilter));

function showPopover(open, { focus = false } = {}) {
  popover.hidden = !open;
  addFilter.setAttribute("aria-expanded", String(open));
  if (open) popover.querySelector("input")?.focus();
  else if (focus) addFilter.focus();
}

function placeFilters() {
  if (phone.matches) showPopover(false);
  else if (sheet.open) sheet.close();
  $(phone.matches ? "#filter-slot" : "#popover").append($("#facets"));
}
phone.addEventListener("change", placeFilters);
addFilter.addEventListener("click", () => {
  if (phone.matches) sheet.showModal();
  else showPopover(popover.hidden);
});
document.addEventListener("pointerdown", (e) => {
  if (!popover.hidden && !popover.contains(e.target) && !addFilter.contains(e.target)) showPopover(false);
});
popover.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  e.preventDefault();
  showPopover(false, { focus: true });
});
// Tabbing out closes it. A facet list being redrawn has no relatedTarget, so it stays open.
popover.addEventListener("focusout", (e) => {
  const to = e.relatedTarget;
  if (to && to !== addFilter && !popover.contains(to)) showPopover(false);
});
$("#clear-filters").addEventListener("click", () => {
  go(clearFilters);
  addFilter.focus();
});
sheet.addEventListener("click", (e) => {
  if (e.target === sheet || e.target.closest("[data-close]")) sheet.close();
});

/* ---------- Search box and suggestions ---------- */

const list = $("#suggestions");
let typingTimer;
let suggestions = [];
let cursor = -1;

function closeSuggestions() {
  running.suggest?.abort();
  list.hidden = true;
  cursor = -1;
  input.setAttribute("aria-expanded", "false");
  input.removeAttribute("aria-activedescendant");
}

function highlight(index) {
  cursor = index;
  [...list.children].forEach((item, i) => item.setAttribute("aria-selected", String(i === index)));
  if (index < 0) input.removeAttribute("aria-activedescendant");
  else {
    input.setAttribute("aria-activedescendant", `suggestion-${index}`);
    list.children[index].scrollIntoView({ block: "nearest" });
  }
}

async function suggest(q) {
  let data = null;
  if (q.length >= 2) {
    try {
      data = await get("suggest", `jobs/suggest?${new URLSearchParams({ q })}`);
    } catch {
      return closeSuggestions(); // suggestions are a nicety: the search reports failures
    }
    if (!data) return;
  }
  suggestions = data?.suggestions ?? [];
  if (!suggestions.length || document.activeElement !== input) return closeSuggestions();
  list.replaceChildren(...suggestions.map((s, i) =>
    el("li", { role: "option", id: `suggestion-${i}`, "aria-selected": "false" },
      el("span", null, s.text), el("span", { class: "kind" }, s.kind))));
  list.hidden = false;
  input.setAttribute("aria-expanded", "true");
  highlight(-1);
}

/** A company, skill or city becomes a filter; a title becomes the search. */
function choose({ kind, text }) {
  clearTimeout(typingTimer);
  const key = { company: "company", skill: "skills_all", city: "city" }[kind];
  go((p) => {
    if (key) {
      p.delete("q");
      toggle(p, key, text, true);
    } else {
      p.set("q", text);
    }
  });
}

function commit() {
  clearTimeout(typingTimer);
  const q = input.value.trim();
  if (q === (params().get("q") ?? "")) return search(); // retries after a failure
  go((p) => set(p, "q", q), { replace: typing, fromInput: true });
  typing = true;
}

input.addEventListener("input", () => {
  clearTimeout(typingTimer);
  closeSuggestions(); // the list on screen belongs to the previous text
  typingTimer = setTimeout(() => {
    commit();
    suggest(input.value.trim());
  }, DEBOUNCE_MS);
});

input.addEventListener("keydown", (e) => {
  if (e.isComposing) return;
  if ((e.key === "ArrowDown" || e.key === "ArrowUp") && !list.hidden) {
    e.preventDefault();
    const slots = suggestions.length + 1; // one extra for "back in the text box"
    highlight(((cursor + 1 + (e.key === "ArrowDown" ? 1 : slots - 1)) % slots) - 1);
  } else if (e.key === "ArrowDown") {
    e.preventDefault();
    if (input.value.trim().length >= 2) suggest(input.value.trim());
    else results.querySelector("a")?.focus();
  } else if (e.key === "Escape" && !list.hidden) {
    e.preventDefault(); // keeps the text: Escape on a search box would clear it
    closeSuggestions();
  }
});

input.addEventListener("blur", () => {
  typing = false;
  closeSuggestions();
});
// Keeps focus in the input while a suggestion is pressed.
list.addEventListener("pointerdown", (e) => e.preventDefault());
list.addEventListener("click", (e) => {
  const item = e.target.closest("[role=option]");
  if (item) choose(suggestions[[...list.children].indexOf(item)]);
});

$("#search").addEventListener("submit", (e) => {
  e.preventDefault();
  if (cursor >= 0) return choose(suggestions[cursor]);
  commit();
  closeSuggestions();
  if (phone.matches) input.blur(); // puts the keyboard away
});

/* ---------- Job panel ---------- */

let openId = null;
let lastId = null;
let closing = false;

function jobHref(id) {
  const p = params();
  p.set("job", id);
  return href(p);
}

const linkFor = (id) => [...results.querySelectorAll("a[data-job]")].find((a) => a.dataset.job === String(id));

/** `depth` counts the history entries the panel added, so closing can step back over all of them. */
function openJob(id, { replace = false } = {}) {
  // Beside the list a job adds no history, so that Back still leaves the search.
  const over = !wide.matches && !replace;
  const depth = (history.state?.depth ?? 0) + (over ? 1 : 0);
  typing = false;
  history[!over ? "replaceState" : "pushState"]({ depth }, "", jobHref(id));
  showJob(String(id));
}

function closeJob() {
  if (closing || wide.matches || !params().has("job")) return;
  if (history.state?.depth) {
    closing = true;
    history.go(-history.state.depth);
  } else {
    const p = params();
    p.delete("job");
    history.replaceState(null, "", href(p));
    showJob(null);
  }
}

/** Marks the open job in the list. */
function mark() {
  for (const link of results.querySelectorAll("a[data-job]")) {
    const open = wide.matches && link.dataset.job === openId;
    link.closest("li").classList.toggle("open", open);
    if (open) link.setAttribute("aria-current", "true");
    else link.removeAttribute("aria-current");
  }
}

/** Opens a job; beside the list there is always one, so without an `id` the first. */
async function showJob(id) {
  const chosen = Boolean(id);
  if (!chosen && wide.matches) {
    if (searching) return; // the results on screen are about to go
    id = jobIds[0];
  }
  if (!id) {
    running.job?.abort();
    openId = null;
    document.title = HOME_TITLE;
    if (panel.open) {
      panel.close();
      (linkFor(lastId) ?? $("#results-heading")).focus();
    }
    return;
  }
  if (chosen && sheet.open) sheet.close();
  if (chosen) showPopover(false);
  if (!wide.matches && !panel.open) panel.showModal();
  if (!chosen) document.title = HOME_TITLE;
  if (id === openId) return mark();
  openId = lastId = id;
  mark();
  const box = $("#job"), foot = $("#job-foot");
  const hadFocus = box.contains(document.activeElement) || foot.contains(document.activeElement);
  // Beside the list the last job stays until the next one is there, so nothing flickers.
  if (!wide.matches || !box.children.length) {
    foot.hidden = true;
    box.replaceChildren(el("h2", { id: "job-title", tabindex: "-1" }, "Loading job…"));
    if (hadFocus) box.firstChild.focus();
  }
  let job;
  try {
    job = await get("job", `jobs/${encodeURIComponent(id)}`);
  } catch (error) {
    openId = null;
    foot.hidden = true;
    const gone = error.status === 404;
    box.replaceChildren(
      el("h2", { id: "job-title", tabindex: "-1" }, gone ? "This job is no longer listed" : "Could not load this job"),
      el("p", null, gone ? "It may have been filled or taken down." : explain(error)),
      gone ? "" : retryButton(() => showJob(id)));
    return;
  }
  if (!job) return;
  renderJob(job);
  if (chosen) document.title = `${job.title} at ${job.company} | Lynx Jobs`;
  box.scrollTop = 0;
  if (hadFocus) $("#job-title").focus();
}

function renderJob(job) {
  const facts = [
    ["Salary", salary(job)],
    ["Experience", experience(job) || (job.fresher && "Freshers welcome")],
    ["Location", job.location],
    ["Work mode", job.work_mode ? label(job.work_mode) : job.remote ? "Remote" : ""],
    ["Job type", job.job_type && label(job.job_type)],
    ["Shift", job.shift && label(job.shift)],
    ["Category", job.category],
    ["Industry", job.industry],
    ["Education", job.education || (job.degree && label(job.degree))],
    ["Branch", (job.branches ?? []).join(", ")],
    ["Marks", [job.cgpa_min && `${job.cgpa_min} CGPA`, job.marks_min && `${job.marks_min}%`].filter(Boolean).join(", ")],
    ["Passing out", (job.grad_years ?? []).join(", ")],
    ["Travel", job.travel === null ? "" : job.travel ? "Needed" : "None"],
    ["Relocation", job.relocation === null ? "" : job.relocation ? "Employer helps" : "No help"],
    ["Benefits", (job.benefits ?? []).join(", ")],
    ["Interview", job.walk_in && "Walk-in"],
    ["Open to", job.women && "Women only or preferred"],
    ["Apply by", job.closes_on && day(job.closes_on)],
  ].filter(([, value]) => value);

  const skills = (job.skills ?? []).map((skill) => {
    const button = el("button", { type: "button", class: "skill", title: `Search jobs asking for ${skill}` }, skill);
    button.addEventListener("click", () => {
      history.replaceState(null, "", location.href); // the panel's entry becomes the new search
      go((p) => {
        p.delete("job");
        toggle(p, "skills_all", skill, true);
      }, { replace: true });
      $("#results-heading").focus();
    });
    return el("li", null, button);
  });

  const similar = (job.similar ?? []).map((other) =>
    el("li", null,
      el("a", { href: jobHref(other.id), "data-job": other.id }, other.title || "Untitled role"),
      el("span", null, [other.company, places(other), salary(other)].filter(Boolean).join(", "))));

  $("#job").replaceChildren(
    el("header", { class: "job-head" },
      el("div", { class: "who" }, initials(job.company),
        el("div", null,
          el("p", { class: "company" }, job.company),
          el("p", { class: "when" }, [job.is_active === false && "No longer listed", posted(job)].filter(Boolean).join(". ")))),
      el("h2", { id: "job-title", tabindex: "-1" }, job.title || "Untitled role"),
      facts.length && el("dl", { class: "facts" }, facts.map(([term, value]) =>
        el("div", { class: term === "Salary" && "salary" }, el("dt", null, term), el("dd", null, value))))),
    skills.length ? el("ul", { class: "tags", "aria-label": "Skills" }, skills) : "",
    description(job),
    similar.length ? el("section", { class: "similar" }, el("h3", null, "Similar jobs"), el("ul", null, similar)) : "");

  const url = webUrl(job.url);
  const share = el("button", { type: "button" }, icon("link"), "Copy link");
  share.addEventListener("click", async () => {
    const link = new URL(`?${new URLSearchParams({ job: job.id })}`, location.href).href;
    const said = (await copy(link)) ? "Link copied" : "Could not copy";
    share.lastChild.textContent = $("#status").textContent = said;
  });
  const more = job.company && el("button", { type: "button", class: "ghost more" }, "More from this company");
  if (more) {
    more.addEventListener("click", () => {
      history.replaceState(null, "", location.href); // the panel's entry becomes the new search
      go((p) => {
        clearFilters(p);
        for (const key of ["q", "job"]) p.delete(key);
        p.set("company", job.company);
      }, { replace: !wide.matches });
      $("#results-heading").focus();
    });
  }
  const foot = $("#job-foot");
  foot.hidden = false;
  foot.replaceChildren(...[
    url && el("a", { class: "primary", href: url, target: "_blank", rel: "noopener noreferrer", title: new URL(url).hostname },
      "Apply on company site", icon("external")),
    share, more,
  ].filter(Boolean));
}

const plainClick = (e) => e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey;

document.addEventListener("click", (e) => {
  let link = e.target.closest("a[data-job]");
  // A click anywhere else on a row opens it too, unless it was a control or a text selection.
  if (!link && !e.target.closest("a, button") && !String(getSelection())) {
    link = e.target.closest("#results li")?.querySelector("a[data-job]");
  }
  if (!link || !plainClick(e)) return;
  e.preventDefault();
  openJob(link.dataset.job);
});
$("#close-job").addEventListener("click", closeJob);
panel.addEventListener("click", (e) => e.target === panel && closeJob());
panel.addEventListener("cancel", (e) => {
  e.preventDefault();
  closeJob();
});
// Browsers may close a dialog on a repeated Escape without asking.
panel.addEventListener("close", () => !panel.open && closeJob());

/* ---------- Keys, history, connection ---------- */

document.addEventListener("keydown", (e) => {
  if (e.metaKey || e.ctrlKey || e.altKey || sheet.open || trackers.open) return;
  if (e.target.closest("input, select, textarea, #popover")) return;
  const letter = e.key === "j" ? 1 : e.key === "k" ? -1 : 0;
  const arrow = e.key === "ArrowDown" ? 1 : e.key === "ArrowUp" ? -1 : 0;
  if (panel.open) {
    // Arrows scroll the description; j and k walk the result list.
    const at = jobIds.indexOf(openId ?? lastId);
    if (letter && at >= 0 && jobIds[at + letter]) {
      e.preventDefault();
      openJob(jobIds[at + letter], { replace: true });
      $("#job-title").focus();
    }
    return;
  }
  const step = letter || arrow;
  if (!step || (arrow && e.target.closest("#detail"))) return; // there the arrows scroll
  const links = [...results.querySelectorAll("a[data-job]")];
  if (!links.length) return;
  e.preventDefault();
  const at = links.findIndex((a) => a === document.activeElement || (wide.matches && a.dataset.job === openId));
  const next = links[at < 0 ? 0 : Math.min(links.length - 1, Math.max(0, at + step))];
  next.focus({ preventScroll: true });
  next.closest("li").scrollIntoView({ block: "nearest" });
  if (wide.matches) openJob(next.dataset.job);
});

addEventListener("popstate", () => {
  closing = false;
  typing = false;
  render();
});
addEventListener("online", () => signedIn() && search(true));
addEventListener("offline", () => {
  const problem = $("#problem");
  problem.replaceChildren(el("span", null, explain({})));
  problem.hidden = false;
});

async function loadStats() {
  try {
    const stats = await get("stats", "jobs/stats");
    if (!stats) return;
    $("#stats").textContent = [
      `${count(stats.jobs)} jobs at ${count(stats.companies)} companies`,
      stats.added_today ? `${count(stats.added_today)} new today` : "",
      stats.synced_at && ago(stats.synced_at) ? `updated ${ago(stats.synced_at)}` : "",
    ].filter(Boolean).join(", ");
  } catch {
    // the header line is optional
  }
}

function runTracker(wanted) {
  go((p) => {
    for (const key of [...p.keys()]) if (key !== "sort") p.delete(key);
    for (const [key, value] of wanted) p.append(key, value);
  });
  $("#results-heading").focus();
}
$("#open-trackers").addEventListener("click", () => openTrackers(params(), runTracker));
$("#save-search").addEventListener("click", () => openTrackers(params(), runTracker, { saving: true }));

function begin() {
  closing = false;
  render();
  loadStats();
}

/** Clears the screen for whoever signs in next. */
function stop() {
  clearTimeout(typingTimer);
  for (const ctl of Object.values(running)) ctl.abort();
  closing = true; // so that closing the panel leaves the address as it is
  openId = shownKey = null;
  panel.close();
  sheet.close();
  closeTrackers();
  results.replaceChildren();
  $("#job").replaceChildren();
  $("#job-foot").hidden = true;
  jobIds = [];
  $("#problem").hidden = true;
}

function placeJob() {
  (wide.matches ? $("#detail") : panel).append($("#job-sheet"));
  if (wide.matches) panel.close();
}
wide.addEventListener("change", () => {
  placeJob();
  if (signedIn()) showJob(params().get("job"));
});

placeFilters();
placeJob();
startSession(begin, stop);
