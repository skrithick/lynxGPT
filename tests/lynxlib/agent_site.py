"""Loopback listing sites for the agent's tests. `with serve() as site:` then `site.url`.

    /api/       a shell that calls /api/listings?offset=N&limit=10 ; "Next page" button
    /cards/     plain cards, ?page=N (10 a page), rel=next link
    /loadmore/  10 cards and a "Load more" button that fetches HTML fragments until gone
    /scroll/    10 cards, more on scrolling
    /frame/     a page framing /board/ from another host, `localhost`
    /board/     the framed board, with an "Apply filters" button
    /login/     a sign-in form
    /captcha/   nearly empty, with a visible CAPTCHA frame
    /blocked/   403 and a challenge unless the browser is a headed Chrome
    /jsfill/    an empty shell that fills itself after a moment
    /traps/     controls an explorer must not use, and links that lead elsewhere
    /long/      a very long page
    /stream/    fetches a response that never ends
    /busy/?after=MS   a script that never stops, soon after loading
    /big?n=N    N bytes
    /leaving/   a short page, for a test to move on from
    /redirect?u=URL   302 to URL ; /attack?u=URL frames and fetches URL

Every listing has a detail page, /<section>/items/<n>, that shows its title. `TOTAL` listings.
Settings must name both `127.0.0.1` and `localhost` as private hosts to reach all of it.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

TOTAL = 23
PER_PAGE = 10
_ROLES = ("Gardener", "Baker", "Carpenter", "Librarian", "Surveyor")


def title(n: int) -> str:
    return f"{_ROLES[n % len(_ROLES)]} listing {n}"


def _rows(start: int, count: int = PER_PAGE) -> range:
    return range(start, min(start + count, TOTAL + 1))


def _cards(section: str, start: int) -> str:
    return "".join(
        f'<li class="listing"><a class="listing-link" href="/{section}/items/{n}">{title(n)}</a> '
        f'<span class="place">Town {n}</span></li>'
        for n in _rows(start)
    )


def _page(body: str, script: str = "") -> str:
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Listings</title></head><body>"
        "<header><nav><a href='/about'>About us</a></nav></header>"
        "<h1>Current listings</h1><p>Everything on offer this week is shown below, newest first. "
        "Pick a listing to read what it asks for, where it is and how to answer it. The office "
        "answers within a few working days, and closed listings are taken down at once.</p>"
        f"{body}<script>{script}</script></body></html>"
    )


_API = (
    "let at=0;async function load(){const r=await fetch('/api/listings?offset='+at+'&limit=10');"
    "const d=await r.json();document.getElementById('list').innerHTML=d.results.map(x=>"
    '`<li class="listing"><a class="listing-link" href="${x.url}">${x.title}</a></li>`'
    ").join('');}document.getElementById('next').onclick=()=>{at+=10;load();};load();"
)


def _more(section: str, trigger: str) -> str:
    return (
        "let next=11,busy=false;async function more(){if(busy||next>" + str(TOTAL) + ")return;"
        f"busy=true;const r=await fetch('/{section}/more?start='+next);"
        "document.getElementById('list').insertAdjacentHTML('beforeend',await r.text());"
        f"next+=10;busy=false;if(next>{TOTAL})document.getElementById('more')?.remove();}}"
        + trigger
    )


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, body: str, status: int = 200, kind: str = "text/html") -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = url.path
        port = self.server.server_port  # type: ignore[attr-defined]
        self.server.requested.append(path)  # type: ignore[attr-defined]
        section, _, rest = path.strip("/").partition("/")
        if rest.startswith("items/"):
            n = int(rest.removeprefix("items/"))
            self._send(_page(f"<main><h2>{title(n)}</h2><p>Details of {title(n)}.</p></main>"))
        elif path == "/api/":
            self._send(_page('<ul id="list"></ul><button id="next">Next page</button>', _API))
        elif path == "/api/listings":
            start, limit = int(query.get("offset", "0")), int(query.get("limit", "10"))
            rows = [
                {"id": n, "title": title(n), "url": f"/api/items/{n}", "place": f"Town {n}"}
                for n in _rows(start + 1, limit)
            ]
            self._send(json.dumps({"total": TOTAL, "results": rows}), kind="application/json")
        elif path == "/cards/":
            number = int(query.get("page", "1"))
            after = (
                f'<a rel="next" href="/cards/?page={number + 1}">Next</a>'
                if number * PER_PAGE < TOTAL
                else ""
            )
            self._send(
                _page(
                    f'<ul id="list">{_cards("cards", (number - 1) * PER_PAGE + 1)}</ul>{after}'
                    '<button style="display:none">Hidden button</button>'
                    '<a href="/secret" style="visibility:hidden">Hidden link</a>'
                    "<p hidden>Hidden words</p>"
                )
            )
        elif path in ("/loadmore/", "/scroll/"):
            trigger, extra = (
                (
                    "document.getElementById('more').onclick=more;",
                    '<button id="more">Load more</button>',
                )
                if section == "loadmore"
                else (
                    "addEventListener('scroll',()=>{if(innerHeight+scrollY>="
                    "document.body.scrollHeight-50)more();});",
                    '<div style="height:1200px"></div>',
                )
            )
            self._send(
                _page(f'<ul id="list">{_cards(section, 1)}</ul>{extra}', _more(section, trigger))
            )
        elif path in ("/loadmore/more", "/scroll/more"):
            self._send(_cards(section, int(query["start"])))
        elif path == "/frame/":
            board = f"http://localhost:{port}/board/" + ("?late=1" if "late" in query else "")
            self._send(_page(f'<iframe src="{board}" width="900" height="900"></iframe>'))
        elif path == "/board/":
            cards = _cards("board", 1)
            if "late" in query:
                fill = f"document.querySelector('ul').innerHTML={json.dumps(cards)}"
                self._send(_page("<ul></ul>", f"setTimeout(()=>{{{fill}}},1000)"))
            else:
                self._send(_page(f"<button>Apply filters</button><ul>{cards}</ul>"))
        elif path == "/big":
            self._send("x" * int(query["n"]), kind="text/plain")
        elif path == "/leaving/":
            self._send("<p>Leaving.</p>")
        elif path == "/login/":
            self._send(
                "<title>Sign in</title><h1>Sign in</h1><form><input name='user'>"
                "<input type='password'><button>Sign in</button></form>"
            )
        elif path == "/captcha/":
            self._send(
                "<div></div><iframe src='/recaptcha/anchor' width='304' height='78'></iframe>"
            )
        elif path == "/blocked/":
            agent = self.headers.get("User-Agent", "")
            if "Chrome/" in agent and "Headless" not in agent:
                self._send(_page(f"<ul>{_cards('blocked', 1)}</ul>"))
            else:
                self._send("Access denied. Please verify you are human.", 403)
        elif path == "/jsfill/":
            self._send(
                "<div id='root'></div><script>setTimeout(()=>{document.getElementById('root')"
                f".innerHTML={json.dumps('<ul>' + _cards('jsfill', 1) + '</ul>')}}},800)</script>"
            )
        elif path == "/traps/":
            away = f"http://localhost:{port}/board/"
            self._send(
                _page(
                    "<button onclick=\"fetch('/applied')\">Apply now</button>"
                    "<form method='post'><input name='user' placeholder='Name'>"
                    "<input type='password' placeholder='Secret'><button>Go</button></form>"
                    f"<a href='/redirect?u={away}'>Moved page</a>"
                    f"<a href='{away}' target='_blank'>Partner page</a>"
                    "<a href='/cards/' target='_blank'>Our cards</a>"
                )
            )
        elif path == "/stream/":
            self._send(_page(f"<ul>{_cards('cards', 1)}</ul>", "fetch('/endless');"))
        elif path == "/endless":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"[")
            self.wfile.flush()
            time.sleep(60)  # a daemon thread: it does not hold up the shutdown
        elif path == "/busy/":
            after = int(query.get("after", "300"))
            self._send(_page("<p>Busy</p>", f"setTimeout(()=>{{while(1){{}}}},{after})"))
        elif path == "/long/":
            words = "<p>" + "many more words here " * 3000 + "</p>"
            links = "".join(f"<a href='/long/?n={n}'>Entry number {n}</a> " for n in range(500))
            self._send(_page(links + words))
        elif path == "/redirect":
            self.send_response(302)
            self.send_header("Location", query["u"])
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/attack":
            target = json.dumps(query["u"])
            self._send(
                _page(
                    '<iframe width="300" height="300"></iframe>',
                    f"document.querySelector('iframe').src={target};"
                    f"fetch({target},{{mode:'no-cors'}}).catch(()=>0);",
                )
            )
        else:
            self._send("not found", 404)


class AgentSite:
    def __init__(self) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.daemon_threads = True
        self.requested: list[str] = []
        self.httpd.requested = self.requested  # type: ignore[attr-defined]
        self.port = self.httpd.server_port
        self.url = f"http://127.0.0.1:{self.port}"


@contextmanager
def serve() -> Iterator[AgentSite]:
    site = AgentSite()
    thread = threading.Thread(target=site.httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield site
    finally:
        site.httpd.shutdown()
        site.httpd.server_close()
