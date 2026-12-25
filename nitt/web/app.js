import { count, day, el, icon, markdown, webUrl } from "/ui/dom.js";
import { events, request } from "/ui/session.js";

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

/** "nitt.edu/home/library": where a link leads, without the parts that say nothing. */
const address = (href) => href.replace(/^https?:\/\/(www\.)?/, "").replace(/\/$/, "");

function sourceList(sources) {
  return el("ol", { class: "sources", "aria-label": "Sources" }, sources.map(({ type, title, url }, i) => {
    const href = webUrl(url);
    const inside = [
      el("span", { class: "cite" }, `[${i + 1}]`),
      el("span", { class: "text" }, el("span", { class: "name" }, title || href || "Untitled"),
        href && el("span", { class: "stats" }, address(href))),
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
      ? el("a", { class: "cite", href, target: "_blank", rel: "noopener noreferrer", title: name, "aria-label": name }, `[${n}]`)
      : el("span", { class: "cite", title: name }, `[${n}]`);
  };
  box.replaceChildren(el("div", { class: "prose" }, markdown(answer, cite)),
    ...(sources.length ? [el("h3", { class: "label sources-title" }, "Sources"), sourceList(sources)] : []));
}

/** The answer so far. Its numbers are not links yet: the finished answer has them anew. */
function preview(box) {
  const prose = el("div", { class: "prose" });
  let text = "", drawn = 0;
  return (piece) => {
    text += piece;
    if (!prose.isConnected) box.replaceChildren(prose);
    cancelAnimationFrame(drawn);
    drawn = requestAnimationFrame(() => prose.replaceChildren(markdown(text)));
  };
}

async function ask(text) {
  if (asking || !text) return;
  const mine = (asking = new AbortController());
  const box = el("div", null, el("p", { class: "waiting" }, "Looking through the notices and pages…"));
  const found = el("p", { class: "stats" });
  const turn = el("li", { class: "answer card" },
    el("div", { class: "answer-head" }, el("h2", { class: "asked" }, text), found), box);
  $("#hello").hidden = true;
  $("#again").hidden = false;
  $("#turns").append(turn);
  question.value = "";
  fit();
  $("#send").disabled = true;
  turn.scrollIntoView({ block: "start" });
  try {
    const add = preview(box);
    let reply = null;
    for await (const [name, data] of events("nitt/query/stream", {
      method: "POST",
      body: { question: text, history: turns.slice(-TURNS_SENT) },
      signal: AbortSignal.any([mine.signal, AbortSignal.timeout(120000)]),
    })) {
      if (name === "text") add(data.text);
      else if (name === "answer") reply = data;
    }
    if (!reply) throw new TypeError("the answer broke off");
    showAnswer(box, reply);
    const cited = reply.sources.length;
    found.textContent = cited ? `${count(cited)} cited ${cited === 1 ? "source" : "sources"}` : "";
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
    const button = el("button", { type: "button", class: "ghost item" },
      el("span", null, el("span", { class: "name" }, notice.title),
        el("span", { class: "stats" }, day(notice.published_at) || "No date")),
      /\.pdf$/i.test(notice.canonical_url ?? "") && el("span", { class: "tag neutral" }, "PDF"));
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
