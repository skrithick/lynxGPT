import { ago, count, el, webUrl } from "/ui/dom.js";

const $ = (selector) => document.querySelector(selector);
const TOKEN = "jobs-admin-token";
const REFRESH_MS = 10000;
const STATES = {
  waiting: ["Waiting", "Nothing is waiting for a decision."],
  approved: ["Sent", "Nothing is with Claude or waiting for a merge."],
  failed: ["Claude failed", "Claude has not failed on any site."],
  done: ["Done", "No site runs on a Claude scraper yet."],
};
const ACTIONABLE = ["waiting", "failed"];

let state = "waiting";
let sites = [];
let counts = {};
const selected = new Set();
let timer;
let loading;
let pending = null; // what the confirm button will do

/** Calls the admin API. A rejected token returns to the login form and throws. */
async function api(path, { body, signal } = {}) {
  const token = sessionStorage.getItem(TOKEN) ?? "";
  // Header values must be plain ASCII; anything else cannot be a real token.
  if (!/^[\x20-\x7e]+$/.test(token)) throw signOut("That token was not accepted.");
  const res = await fetch(`/api/jobs/admin/${path}`, {
    method: body ? "POST" : "GET",
    headers: { "X-Admin-Token": token, ...(body && { "Content-Type": "application/json" }) },
    body: body && JSON.stringify(body),
    signal: signal ?? AbortSignal.timeout(30000),
  });
  if (res.status === 401 || res.status === 403) throw signOut("That token was not accepted.");
  const data = await res.json().catch(() => null);
  if (!res.ok || !data) throw new Error(data?.error?.message || `The server could not answer (${res.status}).`);
  return data;
}

function signOut(why) {
  sessionStorage.removeItem(TOKEN);
  clearTimeout(timer);
  loading?.abort();
  selected.clear();
  sites = [];
  $("#sites").replaceChildren();
  $("#board").hidden = $("#sign-out").hidden = true;
  $("#confirm").hidden = true;
  $("#message").textContent = "";
  $("#login").hidden = false;
  report(why);
  $("#token").value = "";
  $("#token").focus();
  return Object.assign(new Error(why), { signedOut: true });
}

function report(text) {
  $("#problem").textContent = text;
  $("#problem").hidden = !text;
}

async function load() {
  clearTimeout(timer);
  loading?.abort();
  const ctl = (loading = new AbortController());
  const asked = state;
  document.body.classList.add("loading");
  try {
    const data = await api(`sites?state=${asked}`, {
      signal: AbortSignal.any([ctl.signal, AbortSignal.timeout(15000)]),
    });
    if (ctl.signal.aborted) return;
    sites = Array.isArray(data.items) ? data.items : [];
    counts = data.counts ?? {};
    for (const slug of selected) if (!sites.some((s) => s.slug === slug)) selected.delete(slug);
    report("");
    $("#login").hidden = true;
    $("#board").hidden = $("#sign-out").hidden = false;
    render(data.total ?? sites.length);
  } catch (error) {
    if (ctl.signal.aborted || error.signedOut) return;
    report(error instanceof TypeError || error.name === "TimeoutError" ? "Could not reach the server." : error.message);
    // The board stays usable for another try, also when the first load is the one that failed.
    $("#login").hidden = true;
    $("#board").hidden = $("#sign-out").hidden = false;
    if (!$("#tabs").children.length) render(0);
  } finally {
    if (loading === ctl) document.body.classList.remove("loading");
  }
  if (counts.approved > 0 && sessionStorage.getItem(TOKEN)) timer = setTimeout(load, REFRESH_MS);
}

function render(total) {
  const focused = document.activeElement?.dataset.key;

  $("#tabs").replaceChildren(...Object.entries(STATES).map(([key, [title]]) => {
    const button = el("button", { type: "button", class: "tile", "aria-pressed": String(key === state), "data-key": `tab ${key}` },
      el("strong", null, count(counts[key])), title);
    button.addEventListener("click", () => show(key));
    return button;
  }));

  const actionable = ACTIONABLE.includes(state);
  $("#sites").replaceChildren(...sites.map((site) => row(site, actionable)));
  $("#sites").hidden = !sites.length;

  const empty = $("#empty");
  empty.hidden = sites.length > 0;
  empty.textContent = STATES[state][1];
  if (sites.length && total > sites.length) {
    empty.hidden = false;
    empty.textContent = `Showing ${count(sites.length)} of ${count(total)}.`;
  }
  renderActions();
  if (focused) [...document.querySelectorAll("[data-key]")].find((n) => n.dataset.key === focused)?.focus();
}

function row(site, actionable) {
  const url = webUrl(site.url);
  const check = actionable && el("input", {
    type: "checkbox", "aria-label": `Select ${site.company}`, "data-key": `check ${site.slug}`,
  });
  if (check) {
    check.checked = selected.has(site.slug);
    check.addEventListener("change", () => {
      if (check.checked) selected.add(site.slug);
      else selected.delete(site.slug);
      renderActions();
    });
  }
  const button = (text, kind, action) => {
    const node = el("button", { type: "button", "data-key": `${kind} ${site.slug}`, "aria-label": `${text}: ${site.company}`, class: kind === "dismiss" && "danger" }, text);
    node.addEventListener("click", action);
    return node;
  };
  const when = site.last_run_at && ago(site.last_run_at);
  return el("li", { class: "site" },
    check || el("span"),
    el("div", null,
      el("h2", null, site.company || site.slug),
      el("p", null, url
        ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer nofollow" }, url)
        : String(site.url ?? "")),
      site.reason && el("p", { class: "reason" }, site.reason),
      site.note && el("p", null, site.note),
      el("p", { class: "meta" }, [
        site.fail_streak ? `${count(site.fail_streak)} ${site.fail_streak === 1 ? "failure" : "failures"} in a row` : "",
        when ? `last run ${when}` : "",
      ].filter(Boolean).join(" · "))),
    el("div", { class: "row-actions" }, actionable && [
      button(state === "failed" ? "Send again" : "Send to Claude", "send", () => send({ slugs: [site.slug] })),
      button("Dismiss", "dismiss", () => askDismiss([site.slug], site.company || site.slug)),
    ]));
}

function renderActions() {
  const actionable = ACTIONABLE.includes(state);
  $("#actions").hidden = !actionable || !sites.length;
  const all = $("#select-all");
  all.checked = sites.length > 0 && selected.size === sites.length;
  all.indeterminate = selected.size > 0 && selected.size < sites.length;
  const n = selected.size ? ` (${count(selected.size)})` : "";
  $("#send-selected").textContent = `Send to Claude${n}`;
  $("#dismiss-selected").textContent = `Dismiss${n}`;
  $("#send-selected").disabled = $("#dismiss-selected").disabled = !selected.size;
  $("#send-all").hidden = state !== "waiting";
  $("#send-all").textContent = `Send all (${count(counts.waiting)})`;
}

function show(next) {
  state = next;
  selected.clear();
  sites = [];
  $("#sites").replaceChildren();
  $("#confirm").hidden = true;
  $("#message").textContent = "";
  load();
}

async function post(path, body, done) {
  const buttons = document.querySelectorAll("#board button");
  for (const button of buttons) button.disabled = true;
  $("#confirm").hidden = true;
  let failure = "";
  try {
    const reply = await api(path, { body });
    for (const slug of body.slugs ?? selected) selected.delete(slug);
    $("#message").textContent = done(reply);
  } catch (error) {
    if (error.signedOut) return;
    failure = error instanceof TypeError || error.name === "TimeoutError"
      ? "No answer from the server. Check the list before trying again." : error.message;
  }
  for (const button of buttons) button.disabled = false;
  await load();
  if (failure) report(failure);
  if (!document.activeElement || document.activeElement === document.body) $("#tabs button")?.focus();
}

const sitesWord = (n) => `${count(n)} ${n === 1 ? "site" : "sites"}`;
const send = (body) => post("sites/claude", body, (r) => `Sent ${sitesWord(r.approved)} to Claude.`);

function ask(text, yes, action) {
  pending = action;
  $("#confirm-text").textContent = text;
  $("#confirm-yes").textContent = yes;
  $("#confirm").hidden = false;
  $("#confirm-yes").focus();
}

function askDismiss(slugs, name) {
  ask(`Stop trying ${name}? It will not be scraped again.`, "Dismiss", () =>
    post("sites/dismiss", { slugs }, (r) => `Dismissed ${sitesWord(r.dismissed)}.`));
}

$("#login").addEventListener("submit", (e) => {
  e.preventDefault();
  sessionStorage.setItem(TOKEN, $("#token").value.trim());
  report("");
  load();
});
$("#sign-out").addEventListener("click", () => signOut(""));
$("#select-all").addEventListener("change", (e) => {
  selected.clear();
  if (e.target.checked) for (const site of sites) selected.add(site.slug);
  for (const box of document.querySelectorAll("#sites input")) box.checked = e.target.checked;
  renderActions();
});
$("#send-selected").addEventListener("click", () => send({ slugs: [...selected] }));
$("#dismiss-selected").addEventListener("click", () => askDismiss([...selected], sitesWord(selected.size)));
$("#send-all").addEventListener("click", () =>
  ask(`Send all ${sitesWord(counts.waiting)} to Claude? This uses the account's Claude limits.`,
    `Yes, send ${count(counts.waiting)}`, () => send({ all: true })));
$("#confirm-yes").addEventListener("click", () => pending?.());
$("#confirm-no").addEventListener("click", () => {
  $("#confirm").hidden = true;
  $("#tabs button[aria-pressed=true]")?.focus();
});

if (sessionStorage.getItem(TOKEN)) load();
else {
  $("#login").hidden = false;
  $("#token").focus();
}
