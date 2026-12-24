# Scraper scripts

A script is ONE standalone, synchronous Python file. It is statically checked, then run in a
process of its own.

```python
from lynxlib.scripts import Context

META = {"slug": "acme", "version": 1, "sdk": 1, "strategy": "api", "allowed_domains": ["acme.com"]}


def scrape(ctx: Context) -> list[dict]: ...
```

- META: a dict literal with exactly these keys: slug, version, sdk (must be 1), strategy ("api",
  "html" or "browser"), allowed_domains (a non-empty list of strings; subdomains are included).
- `scrape(ctx)` returns a list of dicts, one per record. Every record has `title` and an absolute
  `url`; the task names the other keys.
- Imports allowed, and no others: json, re, urllib.parse, bs4, typing, __future__, and from
  lynxlib.scripts: Context, FetchError, HttpError, BlockedError, UnreachableError, Response.
- Top level: imports, a docstring, `NAME = <literal>` constants and functions. Exactly one
  `scrape`, taking one argument; helper functions are fine.
- Forbidden: classes, async and await, global and nonlocal, eval, exec, compile, open, getattr,
  setattr, globals, vars, input, any name starting with `__`, assigning to an attribute, and
  attributes outside those of ordinary Python values, bs4, ctx and a Playwright page.
- All network access goes through ctx, and only to allowed_domains. Never invent data.

## Attributes
- ctx.site_url, ctx.allowed_domains, ctx.mode ("headless" or "headed")
- ctx.log(msg, **fields): write a log line.

## ctx.http
Few requests at a time per host (one, unless the operator set more), with delays and retries.
- get(url, params=None, headers=None) -> Response
- get_json(url, params=None, headers=None) -> parsed JSON
- post(url, json=None, data=None, headers=None) -> Response
- post_json(url, json=None, data=None, headers=None) -> parsed JSON
- Response: .status, .url, .text, .content, .headers, .encoding, .content_type, .json()
- Errors: FetchError is the base; HttpError (other 4xx), BlockedError (401, 403, 429),
  UnreachableError (5xx and network). Let them propagate unless you can recover.

## Browser
Chromium, started on first use; images, fonts and media are blocked and the page stays on the
allowed domains.
- ctx.page: the Playwright sync Page, for what the methods below do not cover.
- ctx.goto(url): open a page and wait for it to settle. Raises the same errors as ctx.http.
- ctx.scroll_until_stable(max_rounds=30, pause_s=0.6, item_selector=None) -> rounds: infinite
  scroll.
- ctx.click_until_gone(selector, max_clicks=50, pause_s=0.6) -> clicks: "Load more" buttons, until
  gone, hidden or disabled.
- ctx.wait_for_items(selector, timeout_s=15.0, frame_url_contains=None) -> bool: wait for a JS
  page, or with `frame_url_contains` its iframe, to show its items; False if it never does.
- ctx.wait_for_text(chars=1500, timeout_s=8.0) -> bool: wait for a JS page to fill in its text;
  False if it stays short.
- ctx.html(frame_url_contains=None) -> HTML of the page, or of the first iframe whose URL
  contains the string.
- ctx.frame_url(url_contains) -> that iframe's URL or None; pass it to ctx.abs_url as `base` for
  links read from the frame.
- ctx.close(): the run closes the browser itself; a script need not.

## Helpers
- ctx.soup(html) -> BeautifulSoup
- ctx.abs_url(href, base=None, soup=None) -> absolute URL or None. base defaults to the current
  page or site_url; pass the page's soup so that its `<base href>` is honoured.
- ctx.clean(text) -> plain text with whitespace collapsed, or None
- ctx.paginate(fetch_page, start=1, max_pages=None) -> list: calls fetch_page(n) -> list[dict],
  drops repeated items, and stops on an empty page or 5 pages of nothing but repeats. A run that
  stops at max_pages counts as incomplete.
- ctx.schema_data(html, schema_type) -> dict: the page's schema.org (JSON-LD) entry of that type,
  as it stands, or {}.
- ctx.page_description(html, selector=None, *, schema_type, fields, as_html=False) -> str or None:
  a detail page's text, from `selector`, from its schema.org data of type `schema_type` (the
  properties in `fields`), or from the page itself. With as_html=True it keeps the markup, takes
  all that `selector` matches, and `fields` may be a dict of property -> heading ("" for none).
- ctx.fetch_details(items, fetch, workers=None, only=None) -> list: fetch(item) -> dict or None
  per item, in parallel, skipping items where only(item) is False and those whose details are
  stored already; non-empty values are merged into the item, and a failure leaves the item as it
  was. Use workers=1 when fetch uses the browser.

## Example: api (a JSON endpoint)
```python
def scrape(ctx: Context) -> list[dict]:
    def page(n: int) -> list[dict]:
        data = ctx.http.get_json("https://acme.com/api/items", params={"page": n})
        return [{"title": i["title"], "url": i["absolute_url"]} for i in data["results"]]

    return ctx.paginate(page)
```

## Example: html (static pages and detail pages)
```python
def scrape(ctx: Context) -> list[dict]:
    def page(n: int) -> list[dict]:
        soup = ctx.soup(ctx.http.get("https://acme.com/items", params={"page": n}).text)
        return [
            {"title": ctx.clean(a.get_text()), "url": ctx.abs_url(a.get("href"))}
            for a in soup.select("li.card a.link")
        ]

    def detail(item: dict) -> dict | None:
        soup = ctx.soup(ctx.http.get(item["url"]).text)
        body = soup.select_one(".description")
        return {"description": ctx.clean(body.get_text() if body else None)}

    return ctx.fetch_details(ctx.paginate(page), detail)
```

## Example: browser (rendered by JavaScript, load more or infinite scroll)
```python
def scrape(ctx: Context) -> list[dict]:
    ctx.goto("https://acme.com/items")
    ctx.click_until_gone("button.load-more")
    # or: ctx.scroll_until_stable(item_selector="li.card")
    soup = ctx.soup(ctx.html())
    return [
        {"title": ctx.clean(a.get_text()), "url": ctx.abs_url(a.get("href"))}
        for a in soup.select("li.card a")
    ]
```
