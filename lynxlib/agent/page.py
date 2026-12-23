"""Reading a page, frames included: repeated cards, the next link, what selectors match, and the
numbered view a model steers by.

What a page says is data: it is cut to size here and nothing in it is run.
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from playwright.async_api import ElementHandle, Frame, Page

_TEXT_LEN_JS = "() => (document.body ? document.body.innerText.length : 0)"

# The tags and classes under an element, alike neighbours once, for writing selectors.
_OUTLINE_JS = """root => {
  const name = e => e.tagName.toLowerCase()
    + [...e.classList].slice(0, 3).map(c => '.' + CSS.escape(c)).join('');
  const lines = [name(root)];
  let size = 0;
  const walk = (e, depth) => {
    let last = '';
    for (const child of e.children) {
      if (size > 600) return;
      if (/^(script|style|noscript|svg|nav|header|footer)$/i.test(child.tagName)) continue;
      const line = '  '.repeat(depth) + name(child).slice(0, 80);
      if (line === last) continue;
      last = line;
      lines.push(line);
      size += line.length + 1;
      if (depth < 5) walk(child, depth + 1);
    }
  };
  walk(root, 1);
  return lines.join('\\n').slice(0, 600);
}"""

# Obfuscated class names are kept (only per-item ids with 4+ digits are dropped); a candidate
# must be >=90% link-bearing cards with >=80% distinct links, which rejects navigation and footer
# lists; nested candidates are collapsed.
_CARDS_JS = """() => {
  const keep = c => !/\\d{4,}/.test(c) && !/^(active|selected|open|hover|focus)$/i.test(c);
  const css = el => [...el.classList].filter(keep).map(c => '.' + CSS.escape(c)).join('');
  const rel = el => el.tagName.toLowerCase() + css(el);
  const good = e => {
    const l = e.tagName === 'A' ? e : e.querySelector('a[href]');
    const t = (e.innerText || '').trim();
    return l && e.getClientRects().length && t.length >= 8 && t.length <= 2000 ? l : null;
  };
  // some sites wrap the whole page in one form
  const chrome = el => {
    const form = el.closest('form');
    return el.closest('nav,header,footer,aside')
      || (form && form.innerText.length <= document.body.innerText.length / 2);
  };
  const outline = OUTLINE;
  const selectors = new Set();
  for (const el of document.querySelectorAll('li,article,tr,div,section,a')) {
    if (chrome(el) || !good(el)) continue;
    const tag = el.tagName.toLowerCase();
    const parent = el.parentElement;
    const own = css(el);
    selectors.add(own ? tag + own : parent && css(parent)
      ? rel(parent) + ' > ' + tag : tag);
  }
  const found = [];
  for (const sel of selectors) {
    let all;
    try { all = [...document.querySelectorAll(sel)]; } catch (e) { continue; }
    const ok = all.filter(good);
    if (ok.length < 3 || ok.length < 0.9 * all.length) continue;
    if (!sel.includes('.') && !/^(li|article|tr)$/.test(sel)) continue;
    if (new Set(ok.map(e => good(e).href)).size < 0.8 * ok.length) continue;
    const el = ok[0];
    const link = good(el);
    const head = el.querySelector('h1,h2,h3,h4,h5,[role=heading]');
    const samples = ok.slice(0, 3).map(e => {
      const h = e.querySelector('h1,h2,h3,h4,h5,[role=heading]') || e;
      return {text: (h.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 120),
              href: String(good(e).href).slice(0, 500)};
    });
    found.push({selector: sel, count: ok.length, el, samples,
      title: head ? rel(head) : (link === el ? '.' : rel(link)),
      url: link === el ? '.' : rel(link)});
  }
  found.sort((a, b) => b.count - a.count);
  const kept = [];
  for (const f of found) {
    if (kept.some(k => k.el.contains(f.el) || f.el.contains(k.el))) continue;
    kept.push(f);
  }
  return kept.map(({el, ...rest}) => ({...rest, outline: outline(el)}));
}""".replace("OUTLINE", _OUTLINE_JS)

_NEXT_JS = r"""() => {
  const here = new URL(location.href);
  const isNext = a => /\bnext\b/i.test(a.getAttribute('rel') || '')
    || /\bnext\b/i.test(a.getAttribute('aria-label') || '')
    || /^(next( page)?|[›»>]|next\s*[›»>])$/i.test((a.innerText || '').trim());
  const link = [...document.querySelectorAll('a[href]')]
    .find(a => !a.closest('header,footer') && isNext(a));
  if (!link) return null;
  const aria = link.getAttribute('aria-label');
  const relNext = (link.getAttribute('rel') || '').split(/\s+/).includes('next');
  const changed = [...new URL(link.href).searchParams]
    .filter(([k, v]) => here.searchParams.get(k) !== v);
  const classes = [...link.classList].map(c => '.' + CSS.escape(c)).join('');
  return {
    selector: relNext ? 'a[rel~="next"]' : aria ? 'a[aria-label=' + JSON.stringify(aria) + ']'
      : classes ? 'a' + classes : null,
    href: link.href,
    params: changed.map(([k, v]) => k + '=' + v),
  };
}"""

# A button that adds to the list, with a selector that finds it and nothing before it.
_MORE_JS = r"""() => {
  const all = document.querySelectorAll('button,a,[role=button],input[type=button]');
  for (const el of all) {
    const text = (el.innerText || el.value || '').replace(/\s+/g, ' ').trim();
    if (text.length > 60 || !/\b(load|show|view)\s+more\b/i.test(text)) continue;
    if (el.closest('nav,header,footer') || !el.getClientRects().length) continue;
    const tag = el.tagName.toLowerCase();
    const aria = el.getAttribute('aria-label');
    const classes = [...el.classList].map(c => '.' + CSS.escape(c)).join('');
    const selector = [
      el.id && !/\d{4,}/.test(el.id) ? tag + '#' + CSS.escape(el.id) : null,
      aria ? tag + '[aria-label=' + JSON.stringify(aria) + ']' : null,
      classes ? tag + classes : null,
    ].find(s => s && document.querySelector(s) === el);
    if (selector) return selector;
  }
  return null;
}"""

_CHECK_JS = """([cardSel, fields]) => {
  const abs = h => { try { return new URL(h, document.baseURI).href; } catch { return h; } };
  const cards = [...document.querySelectorAll(cardSel)];
  const res = {cards: cards.length, fields: {}};
  for (const [name, sel] of Object.entries(fields)) {
    let matched = 0;
    const samples = [];
    for (const card of cards) {
      const el = (sel === '' || sel === '.') ? card : card.querySelector(sel);
      if (!el) continue;
      let v;
      if (name === 'url') {
        const h = el.closest('[href]') || el.querySelector('[href]');
        v = h ? abs(h.getAttribute('href')) : '';
      } else {
        v = (el.textContent || '').replace(/\\s+/g, ' ').trim();
      }
      if (!v) continue;
      matched++;
      if (samples.length < 3) samples.push(v.slice(0, 120));
    }
    res.fields[name] = {matched, samples};
  }
  if (!cards.length || Object.values(res.fields).some(f => !f.matched)) {
    const main = document.querySelector('main,[role=main],article') || document.body;
    res.outline = (OUTLINE)(main);
  }
  return res;
}""".replace("OUTLINE", _OUTLINE_JS)

# The visible text, and the visible links, buttons and fields, both no longer than asked for.
_VIEW_JS = """([chars, count]) => {
  const shown = el => el.getClientRects().length
    && el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
  const one = s => (s || '').replace(/\\s+/g, ' ').trim();
  const found = [], info = [];
  const sel = 'a[href],button,input:not([type=hidden]),select,textarea,summary,'
    + '[role=button],[role=link],[role=tab],[onclick]';
  // the page's own controls first, so that a long menu cannot crowd them out
  const chrome = el => (el.closest('nav,header,footer') ? 1 : 0);
  const all = [...document.querySelectorAll(sel)].sort((a, b) => chrome(a) - chrome(b));
  for (const el of all) {
    if (found.length >= count) break;
    if (!shown(el)) continue;
    const tag = el.tagName;
    const type = (el.getAttribute('type') || '').toLowerCase();
    const pressed = tag === 'INPUT' && ['button', 'submit', 'reset', 'image'].includes(type);
    const kind = tag === 'A' || el.getAttribute('role') === 'link' ? 'link'
      : tag === 'SELECT' ? 'select'
      : (tag === 'INPUT' && !pressed) || tag === 'TEXTAREA' ? 'input' : 'button';
    const label = el.getAttribute('aria-label')
      || (kind === 'input' || kind === 'select'
          ? (el.labels && el.labels[0] && el.labels[0].innerText)
            || el.getAttribute('placeholder') || el.getAttribute('name') || type
          : el.innerText || (pressed ? el.value : '') || el.getAttribute('title'));
    found.push(el);
    info.push({kind, label: one(label).slice(0, 80),
      href: tag === 'A' ? String(el.href) : null});
  }
  const text = (document.body ? document.body.innerText : '')
    .replace(/[ \\t]+/g, ' ').replace(/\\s*\\n\\s*/g, '\\n').trim().slice(0, chars);
  return {found, info, text};
}"""


# Words of controls that send something or sign someone in; "Apply filters" only narrows a list.
_UNSAFE_WORDS = re.compile(
    r"\b(apply(?!\s*(?:filters?|search)\b)|sign[\s-]?(?:in|up|on)|log[\s-]?(?:in|on)|register"
    r"|submit|create (?:an )?account|send (?:my |your )?application)",
    re.I,
)
_SEARCH_WORDS = re.compile(r"\b(search|find|filter)\b", re.I)
# What a click or the Enter key on an element would reach: its kind and its words.
_CONTROL_JS = """(element, enter) => {
  const el = element.closest('button,input,select,textarea,a,label,[role=button]') || element;
  const form = enter ? element.form || element.closest('form') : null;
  const root = form || el;
  const nodes = [root, ...root.querySelectorAll('input,button,img,[aria-label]')];
  const secret = nodes.some(n => n.tagName === 'INPUT' && (n.type === 'password'
    || n.type === 'file'));
  const submits = n => (n.tagName === 'INPUT' && (n.type === 'submit' || n.type === 'image'))
    || (n.tagName === 'BUTTON' && n.type === 'submit' && !!n.form);
  const pressed = n => n.tagName === 'BUTTON'
    || (n.tagName === 'INPUT' && ['button', 'submit', 'reset'].includes(n.type));
  const spoken = form ? nodes.filter(submits) : nodes;
  const words = spoken.map(n => [n.tagName === 'FORM' ? '' : n.innerText,
    pressed(n) ? n.value : '', n.getAttribute('aria-label'), n.getAttribute('title'),
    n.getAttribute('alt')].filter(Boolean).join(' ')).join(' ');
  // the forms that the click or the key would send, and whether each could be a search
  const sent = form ? [form] : nodes.filter(submits).map(n => n.form);
  const asks = f => !!f && ![...f.elements].some(n => n.tagName === 'TEXTAREA'
    || ['password', 'file', 'email', 'tel'].includes(n.type));
  const marked = f => !!f && (!!f.closest('[role=search]')
    || [...f.elements].some(n => n.type === 'search'));
  return {secret, words: words.replace(/\\s+/g, ' '), submit: !form && nodes.some(submits),
    post: !!form && (form.getAttribute('method') || '').toLowerCase() === 'post',
    asks: sent.length > 0 && sent.every(asks), marked: sent.length > 0 && sent.every(marked)};
}"""


async def unsafe_control(handle: ElementHandle, *, enter: bool = False) -> str | None:
    """Why `handle` must not be clicked, or with `enter` have Enter pressed in it; None if it may.

    Refused are sign-in and apply controls, password and file fields, and submit controls and
    Enter in a form that posts unless they make a search: a form marked or worded as one, that
    asks for no password, file, address, number or long text.
    """
    found: dict[str, Any] = await handle.evaluate(_CONTROL_JS, enter)
    if found["secret"]:
        return "it is a password or file field, or its form has one"
    if word := _UNSAFE_WORDS.search(found["words"]):
        return f"it is a '{word.group(0)}' control"
    if found["asks"] and (found["marked"] or _SEARCH_WORDS.search(found["words"])):
        return None
    if found["submit"]:
        return "it submits a form"
    if found["post"]:
        return "Enter would send a form"
    return None


@dataclass
class CardCandidate:
    selector: str
    count: int
    frame_url: str | None
    samples: list[dict[str, str]]
    title_selector: str | None = None
    url_selector: str | None = None
    outline: str = ""  # of the first card


@dataclass
class FieldReport:
    name: str
    selector: str
    matched: int
    samples: list[str]


@dataclass
class SelectorReport:
    card_selector: str
    cards: int
    frame_url: str | None = None
    fields: list[FieldReport] = field(default_factory=list)
    outline: str = ""  # of the page's main part, when a selector matched nothing

    def to_text(self, cap: int = 1500) -> str:
        where = f" in frame {self.frame_url}" if self.frame_url else ""
        lines = [f"cards {self.card_selector!r}: {self.cards}{where}"]
        for f in self.fields:
            lines.append(f"{f.name} {f.selector!r}: matched {f.matched}/{self.cards} {f.samples}")
        if self.outline:
            lines.append(f"The page's main part:\n{self.outline}")
        return "\n".join(lines)[:cap]


@dataclass
class Element:
    number: int
    label: str
    frame_url: str | None  # None in the page itself
    handle: ElementHandle


@dataclass
class View:
    text: str
    elements: list[Element]  # those `text` lists; `elements[i].number == i + 1`


def _frames(page: Page) -> list[Frame]:
    return [page.main_frame, *(f for f in page.frames if f is not page.main_frame)]


async def visible_text_len(page: Page) -> int:
    """Length of the rendered text, summed over all frames."""
    from playwright.async_api import Error as PlaywrightError

    total = 0
    for f in _frames(page):
        with contextlib.suppress(PlaywrightError):
            total += int(await f.evaluate(_TEXT_LEN_JS))
    return total


async def find_cards(page: Page, limit: int = 5) -> list[CardCandidate]:
    """Repeated link-bearing elements (likely a listing's cards), most numerous first."""
    from playwright.async_api import Error as PlaywrightError

    out: list[CardCandidate] = []
    for f in _frames(page):
        try:
            groups: list[dict[str, Any]] = await f.evaluate(_CARDS_JS)
        except PlaywrightError:
            continue
        frame_url = None if f is page.main_frame else f.url
        out += [
            CardCandidate(
                g["selector"],
                g["count"],
                frame_url,
                g["samples"],
                g["title"],
                g["url"],
                g["outline"],
            )
            for g in groups
        ]
    return sorted(out, key=lambda c: -c.count)[:limit]


async def find_next_link(page: Page) -> dict[str, Any] | None:
    """The page's "next page" link: a selector, its URL and the query params it changes."""
    from playwright.async_api import Error as PlaywrightError

    try:
        link: dict[str, Any] | None = await page.evaluate(_NEXT_JS)
    except PlaywrightError:
        return None
    return link


async def find_load_more(page: Page, frame_url: str | None = None) -> str | None:
    """A selector of the "load more" button of the page, or of the frame at `frame_url`."""
    from playwright.async_api import Error as PlaywrightError

    for f in _frames(page):
        if frame_url and f.url != frame_url:
            continue
        with contextlib.suppress(PlaywrightError):
            if selector := await f.evaluate(_MORE_JS):
                return str(selector)
        if not frame_url:
            break  # the page itself only
    return None


async def check_selectors(
    page: Page, card: str, fields: dict[str, str], frame: str | None = None
) -> SelectorReport:
    """Count cards and per-field matches in the first frame that has the cards; with `frame`,
    in the first child frame whose URL contains it."""
    from playwright.async_api import Error as PlaywrightError

    missed = ""
    for f in _frames(page):
        if frame and (f is page.main_frame or frame not in f.url):
            continue
        try:
            raw: dict[str, Any] = await f.evaluate(_CHECK_JS, [card, fields])
        except PlaywrightError:
            continue
        missed = missed or raw.get("outline", "")
        if raw["cards"] or frame:
            return SelectorReport(
                card,
                raw["cards"],
                None if f is page.main_frame else f.url,
                [
                    FieldReport(n, fields[n], v["matched"], v["samples"])
                    for n, v in raw["fields"].items()
                ],
                raw.get("outline", ""),
            )
    none = [FieldReport(n, s, 0, []) for n, s in fields.items()]
    return SelectorReport(card, 0, None, none, missed)


async def _on_screen(frame: Frame) -> bool:
    """Whether the frame and every frame around it can be seen."""
    while frame.parent_frame is not None:
        element = await frame.frame_element()
        if not await element.is_visible():
            return False
        frame = frame.parent_frame
    return True


async def view(page: Page, cap: int) -> View:
    """The page as a model sees it, at most `cap` characters: title, URL, the numbered links,
    buttons and fields (up to half of it) and the visible text, frames included."""
    from playwright.async_api import Error as PlaywrightError

    lines: list[str] = []
    elements: list[Element] = []
    texts: list[str] = []
    title = ""
    with contextlib.suppress(PlaywrightError):
        title = await page.title()
    head = f"title: {' '.join(title.split())[:200]}\nurl: {page.url[:500]}\n"
    room, full = cap // 2, False
    for f in _frames(page):
        frame_url = None if f is page.main_frame else f.url
        try:
            if not await _on_screen(f):
                continue
            result = await f.evaluate_handle(_VIEW_JS, [cap, cap // 16])
            info: list[dict[str, Any]] = await (await result.get_property("info")).json_value()
            text: str = await (await result.get_property("text")).json_value()
            handles = await (await result.get_property("found")).get_properties()
        except PlaywrightError:  # a frame that went away, or that will not be read
            continue
        where = f"frame {frame_url[:200]}" if frame_url else ""
        if text:
            texts.append(f"[{where}]\n{text}" if where else text)
        heading = where
        for i, item in enumerate(info):
            handle = handles[str(i)].as_element()
            if full or handle is None:
                continue
            number = len(elements) + 1
            line = f'[{number}] {item["kind"]} "{item["label"]}"'
            if item["href"]:
                line += f" -> {item['href'][:200]}"
            added = f"{heading}:\n{line}" if heading else line
            if len(added) + 1 > room:
                full = True
                lines.append("(more not listed)")
                continue
            room -= len(added) + 1
            heading = ""
            lines.append(added)
            elements.append(Element(number, item["label"], frame_url, handle))
    listed = "\n".join(lines)
    body = "\n".join(texts)
    out = f"{head}elements:\n{listed}\ntext:\n{body}"[:cap]
    # a tiny cap can cut into the list
    return View(out, [e for e in elements if f"[{e.number}] " in out])
