import { count, day, el, icon, markdown, webUrl } from "/ui/dom.js";
import { request } from "/ui/session.js";

const $ = (selector) => document.querySelector(selector);
const SHOWN = 40; // notices added to the list at a time
const TURNS_SENT = 3; // as many as the server reads

function explain(error) {
  if (error.status) return `${error.message.replace(/\.$/, "")}.`;
  if (error.name === "TimeoutError") return "The answer took too long. Try again.";
  return "Could not reach the server.";
}

/* ---------- Questions ---------- */

const question = $("#question");
const thread = $("#thread");
let turns = []; // answered ones, oldest first: {question, answer}
let asking = null; // cancels the question on its way

function fit() {
  question.style.height = "auto";
  question.style.height = `${Math.min(question.scrollHeight + 2, 160)}px`;
}

function sourceList(sources) {
  return el("ol", { class: "sources", "aria-label": "Sources" }, sources.map(({ type, title, url }, i) => {
    const href = webUrl(url);
    const inside = [
      el("span", { class: "n" }, String(i + 1)),
      el("span", { class: "name" }, title || href || "Untitled"),
      el("span", { class: "tag neutral" }, type === "notice" ? "Notice" : "Website"),
    ];
    return el("li", null, href
      ? el("a", { href, target: "_blank", rel: "noopener noreferrer" }, inside, icon("external"))
      : el("span", null, inside));
  }));
}

function showAnswer(box, { answer, sources }) {
  const cite = (n) => {
    const href = webUrl(sources[n - 1]?.url);
    if (!sources[n - 1]) return null;
    const name = `Source ${n}: ${sources[n - 1].title}`;
    return href
      ? el("a", { class: "cite", href, target: "_blank", rel: "noopener noreferrer", title: name, "aria-label": name }, String(n))
      : el("span", { class: "cite", title: name }, String(n));
  };
  box.replaceChildren(el("div", { class: "prose" }, markdown(answer, cite)), sources.length ? sourceList(sources) : "");
}

async function ask(text) {
  if (asking || !text) return;
  const mine = (asking = new AbortController());
  const box = el("div", { class: "answer card" }, el("p", { class: "waiting" }, "Looking through the notices and pages…"));
  const turn = el("li", null, el("p", { class: "asked" }, text), box);
  $("#hello").hidden = true;
  $("#again").hidden = false;
  $("#turns").append(turn);
  question.value = "";
  fit();
  $("#send").disabled = true;
  turn.scrollIntoView({ block: "start" });
  try {
    const reply = await request("nitt/query", {
      method: "POST",
      body: { question: text, history: turns.slice(-TURNS_SENT) },
      signal: AbortSignal.any([mine.signal, AbortSignal.timeout(120000)]),
    });
    showAnswer(box, reply);
    turns.push({ question: text, answer: reply.answer });
    $("#status").textContent = "The answer is there.";
  } catch (error) {
    if (mine.signal.aborted) return;
    const again = el("button", { type: "button" }, "Try again");
    again.addEventListener("click", () => {
      turn.remove();
      ask(text);
    });
    box.replaceChildren(el("div", { class: "alert", role: "alert" }, el("span", null, explain(error)), again));
  } finally {
    if (asking === mine) {
      asking = null;
      $("#send").disabled = false;
    }
  }
}

$("#ask").addEventListener("submit", (e) => {
  e.preventDefault();
  ask(question.value.trim());
});
question.addEventListener("input", fit);
question.addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || e.shiftKey || e.isComposing) return;
  e.preventDefault();
  ask(question.value.trim());
});
$("#starters").addEventListener("click", (e) => {
  const button = e.target.closest("button");
  if (button) ask(button.textContent);
});
$("#again").addEventListener("click", () => {
  asking?.abort();
  asking = null;
  turns = [];
  $("#turns").replaceChildren();
  $("#send").disabled = false;
  $("#hello").hidden = false;
  $("#again").hidden = true;
  question.focus();
});

/* ---------- Notices ---------- */

let notices = [];
let shown = SHOWN;

function renderNotices() {
  const words = $("#find").value.toLowerCase().split(/\s+/).filter(Boolean);
  const found = notices.filter(({ title }) => words.every((w) => title.toLowerCase().includes(w)));
  $("#notices").replaceChildren(...found.slice(0, shown).map((notice) => {
    const button = el("button", { type: "button", class: "ghost item" }, icon("doc"),
      el("span", null, el("span", { class: "name" }, notice.title),
        el("span", { class: "stats" }, day(notice.published_at) || "No date")));
    button.addEventListener("click", () => read(notice));
    return el("li", null, button);
  }));
  $("#more").hidden = found.length <= shown;
  $("#board-count").textContent = notices.length ? count(notices.length) : "";
  $("#none").hidden = found.length > 0;
  $("#none").textContent = notices.length ? "No notice has these words in its title." : "No notices have been loaded yet.";
}

async function loadNotices() {
  try {
    notices = await request("nitt/notices", { signal: AbortSignal.timeout(30000) });
    renderNotices();
  } catch (error) {
    $("#none").hidden = false;
    $("#none").textContent = explain(error);
  }
}

const reader = $("#reader");
let opening = 0;

async function read(notice) {
  const mine = ++opening;
  $("#notice-title").textContent = notice.title;
  $("#notice-when").textContent = notice.published_at ? `Issued ${day(notice.published_at)}` : "";
  $("#notice-text").replaceChildren(el("p", null, "Loading…"));
  const href = webUrl(notice.canonical_url);
  $("#notice-foot").hidden = !href;
  $("#notice-foot").replaceChildren(href
    ? el("a", { class: "primary", href, target: "_blank", rel: "noopener noreferrer" }, "Open on nitt.edu", icon("external")) : "");
  reader.showModal();
  $("#notice-title").focus();
  let body;
  try {
    const { versions } = await request(`nitt/notices/${notice.id}`, { signal: AbortSignal.timeout(30000) });
    const text = versions.at(-1)?.text;
    body = text ? markdown(text) : el("p", null, "Its text was not stored. Open the original.");
  } catch (error) {
    body = el("p", null, explain(error));
  }
  if (mine === opening) $("#notice-text").replaceChildren(body);
}

$("#find").addEventListener("input", () => {
  shown = SHOWN;
  renderNotices();
});
$("#more").addEventListener("click", () => {
  shown += SHOWN;
  renderNotices();
});
reader.addEventListener("click", (e) => {
  if (e.target === reader || e.target.closest("#close")) reader.close();
});

loadNotices();
