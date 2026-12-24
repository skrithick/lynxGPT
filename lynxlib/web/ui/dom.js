// Builds what the pages show. Everything from an API is somebody else's text: it only ever reaches
// the page through textContent.

export function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs ?? {})) {
    if (value === null || value === undefined || value === false) continue;
    if (name === "class") node.className = value;
    else node.setAttribute(name, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child !== null && child !== undefined && child !== false && child !== "") node.append(child);
  }
  return node;
}

const SVG = "http://www.w3.org/2000/svg";
const ICONS = new URL("icons.svg", import.meta.url).pathname;

export function icon(name) {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVG, "use");
  use.setAttribute("href", `${ICONS}#${name}`);
  svg.append(use);
  return svg;
}

const calendar = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric" });

/** "19 Dec 2026", or "" for a missing or broken date. */
export const day = (iso) => (Number.isNaN(Date.parse(iso)) ? "" : calendar.format(Date.parse(iso)));

export const count = (n) => Number(n || 0).toLocaleString("en-IN");

const relative = new Intl.RelativeTimeFormat("en", { numeric: "auto" });

export function ago(iso, now = Date.now()) {
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return "";
  const minutes = Math.max(0, (now - then) / 60000);
  if (minutes < 60) return relative.format(-Math.floor(minutes), "minute");
  if (minutes < 1440) return relative.format(-Math.floor(minutes / 60), "hour");
  const days = Math.floor(minutes / 1440);
  if (days < 14) return relative.format(-days, "day");
  if (days < 60) return relative.format(-Math.floor(days / 7), "week");
  if (days < 365) return relative.format(-Math.floor(days / 30), "month");
  return relative.format(-Math.floor(days / 365), "year");
}

export function webUrl(value) {
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
  } catch {
    return null;
  }
}

const INLINE = /(\*\*[^*]+\*\*|\[[^\]]+\]\(https?:[^)\s]+\)|\[\d+\]|https?:\/\/[^\s<>"']*[^\s<>"'.,;:!?)\]*])/;

function inline(text, cite) {
  return text.split(INLINE).map((part, i) => {
    if (i % 2 === 0) return part;
    if (part.startsWith("**")) return el("strong", null, part.slice(2, -2));
    if (/^\[\d+\]$/.test(part)) return cite?.(Number(part.slice(1, -1))) ?? part;
    const [, words, address] = part.match(/^\[([^\]]+)\]\((.+)\)$/) ?? [null, part, part];
    const href = webUrl(address);
    return href ? el("a", { href, target: "_blank", rel: "noopener noreferrer nofollow" }, words) : part;
  });
}

/** A subset of Markdown: headings, lists, bold, links and paragraphs. `cite(n)` may give a node to
 *  stand for a "[n]". */
export function markdown(source, cite) {
  const out = document.createDocumentFragment();
  let list = null, para = null;
  for (const raw of String(source || "").split("\n")) {
    const line = raw.trim();
    const [, heading] = line.match(/^#{1,6} (.+)/) ?? [];
    const [, mark, item] = line.match(/^([-*•]|\d{1,3}[.)]) (.+)/) ?? [];
    if (heading) {
      out.append(el("h3", null, inline(heading, cite)));
      list = para = null;
    } else if (item) {
      const tag = /\d/.test(mark) ? "ol" : "ul";
      if (list?.localName !== tag) {
        out.append((list = el(tag, tag === "ol" && { start: String(parseInt(mark, 10)) })));
      }
      list.append(el("li", null, inline(item, cite)));
      para = null;
    } else if (!line) {
      para = null; // a list may have blank lines between its items
    } else if (para) {
      para.append(" ", ...inline(line, cite));
    } else {
      out.append((para = el("p", null, inline(line, cite))));
      list = null;
    }
  }
  return out;
}
