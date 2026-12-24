"""The script guard, what a script can reach at run time, and the parts of the kit
that need neither a child process nor a browser."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import pytest

import lynxlib.scripts
from lynxlib.core.errors import ConfigError
from lynxlib.deps import Settings
from lynxlib.scripts import Context, child
from lynxlib.scripts.guard import (
    KIT_NAMES,
    GuardViolation,
    check_source,
    ensure_safe,
    pin_meta,
    read_meta,
)
from lynxlib.scripts.settings import ScriptSettings

META = '{"slug": "a", "version": 1, "sdk": 1, "strategy": "api", "allowed_domains": ["a.com"]}'
HEAD = f"from lynxlib.scripts import Context\nMETA = {META}\n"
OK_BODY = "def scrape(ctx: Context) -> list[dict]:\n    return []\n"


def script(body: str = OK_BODY, head: str = HEAD) -> str:
    return head + body


VALID = {
    "api": script(
        "import json\n\ndef scrape(ctx):\n    def page(n):\n"
        "        d = ctx.http.get_json('https://a.com/x', params={'page': n})\n"
        "        return [{'title': j['t'], 'url': j['u']} for j in d]\n"
        "    return ctx.paginate(page)\n"
    ),
    "html": script(
        "from urllib.parse import urljoin, urlsplit\nfrom bs4 import BeautifulSoup\nimport re\n"
        "PAT = 'x'\nLIMIT: int = 3\n\n"
        "def helper(s):\n    return s.strip()\n\n"
        "def scrape(ctx):\n    s = BeautifulSoup(ctx.http.get('https://a.com').text, 'lxml')\n"
        "    bare = urlsplit('https://a.com/x?y=1')._replace(query='').geturl()\n"
        "    return [{'title': helper(a.text), 'url': urljoin(bare, a['href'])}\n"
        "            for a in s.select('a')]\n"
    ),
    "browser": script(
        "def scrape(ctx):\n    ctx.goto('https://a.com')\n    ctx.click_until_gone('#m')\n"
        "    return [{'title': 'x', 'url': 'u'} for _ in ctx.soup(ctx.html()).select('li')]\n"
    ),
    "docstring": '"""Module doc."""\nimport urllib.parse\nimport typing\n' + script(),
    "dunder_name": script("def scrape(ctx):\n    return [] if __name__ == '' else []\n"),
    "plain_format": script("def scrape(ctx):\n    return ['{0} of {n}'.format(1, n=2)]\n"),
    "file_words": script("def scrape(ctx):\n    return ['File: report', 'file:', 'file: 2']\n"),
    "template_in_evaluate": script(
        "def scrape(ctx):\n    ctx.page.evaluate('els => els.map(el => `${el._id}`)')\n"
        "    ctx.page.eval_on_selector('a', 'el => `${el._id}`')\n    return []\n"
    ),
    "template_in_a_block": script(
        "JS = '() => { return items.map(el => `${el._id}`) }'\n\ndef scrape(ctx):\n    return []\n"
    ),
    "javascript": script(
        "def scrape(ctx):\n    ctx.page.evaluate('() => { return window._x }')\n"
        "    return ctx.page.evaluate('({a: this.__data, b: [x._y]})')\n"
    ),
    "own_path_argument": script(
        "def get(path):\n    return path\n\ndef scrape(ctx):\n    return [get(path='x')]\n"
    ),
    "type_of_a_value": script("def scrape(ctx):\n    return [type(ctx).__name__]\n"),
    "keyword_pattern": script(
        "def scrape(ctx):\n    match ctx:\n        case object(mode='headless'):\n"
        "            return []\n"
    ),
    "playwright": script(
        "def scrape(ctx):\n    with ctx.page.expect_response('**/api') as caught:\n"
        "        ctx.page.get_by_role('button').first.click()\n"
        "    ctx.page.keyboard.press('End')\n"
        "    return caught.value.json()\n"
    ),
}


@pytest.mark.parametrize("name", list(VALID))
def test_valid(name: str) -> None:
    assert check_source(VALID[name]) == []
    ensure_safe(VALID[name])


BAD_IMPORTS = [
    "import os",
    "import sys",
    "import subprocess",
    "import socket",
    "import requests",
    "import httpx",
    "import urllib.request",
    "import urllib",
    "from urllib import request",
    "import playwright",
    "from pathlib import Path",
    "import shutil",
    "import importlib",
    "import ctypes",
    "import pickle",
    "import builtins",
    "import threading",
    "import asyncio",
    "from . import x",
    "from lynxlib.deps import Settings",
    "import lynxlib",
    "import lynxlib.scripts.executor",
    "from lynxlib.scripts.executor import os",
    "from lynxlib.scripts import executor",
    "from lynxlib.scripts import settings",
    "from lynxlib.scripts import *",
    "from typing import sys",
    "from re import _compiler",
    "from json import dumps as __builtins__",
    "import re as __builtins__",
]


@pytest.mark.parametrize("line", BAD_IMPORTS)
def test_bad_imports(line: str) -> None:
    assert check_source(script(head=HEAD + line + "\n")), line


def body(statement: str) -> str:
    return f"def scrape(ctx):\n    {statement}\n    return []\n"


BAD_BODIES = {
    "eval": body("eval('[]')"),
    "exec": body("exec('x=1')"),
    "compile": body("compile('1', 'x', 'eval')"),
    "open": body("open('/etc/passwd')"),
    "__import__": body("__import__('os')"),
    "globals": body("globals()"),
    "getattr": body("getattr(ctx, '__cla' + 'ss__')"),
    "setattr": body("setattr(ctx, 'x', 1)"),
    "input": body("input()"),
    "breakpoint": body("breakpoint()"),
    "dunder_attr": body("ctx.__class__"),
    "dunder_name": body("__builtins__"),
    "subclasses": body("().__class__.__bases__[0].__subclasses__()"),
    "private_attr": body("ctx.http._client"),
    "f_globals": body("ctx.f_globals"),
    "gi_frame": body("ctx.gi_frame"),
    "frame_walk": body("ctx.tb_frame.f_back"),
    "system": body("ctx.system('ls')"),
    "popen": body("ctx.popen('ls')"),
    "module_through_module": body("ctx.typing.sys.modules"),
    "module_on_a_page": body("ctx.soup('').css.api"),
    "match_dunder": body("match ctx:\n        case object(__class__=found):\n            pass"),
    "match_private": body("match ctx:\n        case object(_browser=found):\n            pass"),
    "except_name": body("try:\n        pass\n    except Exception as __builtins__:\n        pass"),
    "def_name": body("def __getattr__(n):\n        pass"),
    "arg_name": body("lambda __builtins__: 1"),
    "file_url": body("ctx.page.goto('file:///etc/passwd')"),
    "launch": body("ctx.page.context.browser.browser_type.launch(executable_path='x')"),
    "upload": body("ctx.page.set_input_files('input', 'x')"),
    "write_file": body("ctx.page.screenshot(path='x.png')"),
    "format_dunder": body("'{0.__class__}'.format(ctx)"),
    "format_private": body("'{0._browser}'.format(ctx)"),
    "format_key": body("'{x[__builtins__]}'.format(x=ctx)"),
    "class": "class A:\n    pass\n\n" + OK_BODY,
    "async": "async def f():\n    pass\n\n" + OK_BODY,
    "await": "def scrape(ctx):\n    return [await x]\n",
    "global": body("global X"),
    "nonlocal": "def scrape(ctx):\n    def f():\n        nonlocal ctx\n    return []\n",
    "toplevel_call": "print('x')\n" + OK_BODY,
    "toplevel_for": "for i in range(3):\n    pass\n" + OK_BODY,
    "non_literal_const": "X = [i for i in range(3)]\n" + OK_BODY,
    "call_const": "X = len('a')\n" + OK_BODY,
    "two_scrapes": OK_BODY + OK_BODY,
    "no_scrape": "def other(ctx):\n    return []\n",
    "scrape_two_params": "def scrape(ctx, x):\n    return []\n",
    "scrape_no_params": "def scrape():\n    return []\n",
    "scrape_assigned": "scrape = 1\n" + OK_BODY,
}


@pytest.mark.parametrize("name", list(BAD_BODIES))
def test_bad_bodies(name: str) -> None:
    assert check_source(script(BAD_BODIES[name])), name


BAD_META = {
    "missing": "",
    "wrong_sdk": f"META = {META.replace('1, "strategy', '2, "strategy')}\n",
    "empty_domains": 'META = {"slug": "a", "version": 1, "sdk": 1, "strategy": "api", '
    '"allowed_domains": []}\n',
    "domains_not_str": 'META = {"slug": "a", "version": 1, "sdk": 1, "strategy": "api", '
    '"allowed_domains": [1]}\n',
    "missing_key": 'META = {"slug": "a", "sdk": 1, "allowed_domains": ["a.com"]}\n',
    "not_dict": "META = 5\n",
}


@pytest.mark.parametrize("name", list(BAD_META))
def test_bad_meta(name: str) -> None:
    assert check_source("from lynxlib.scripts import Context\n" + BAD_META[name] + OK_BODY), name


# Each of these passed the first guard and was run: code execution, files and other hosts.
BYPASSES = {
    "unpickle": ("ctx.settings.parse_raw(b'', proto='pickle', allow_pickle=True)", "settings"),
    "lxml_parser": ("BeautifulSoup('<a/>', 'lxml').builder.default_parser(None)", "builder"),
    "lxml_tree": ("ctx.soup('').getroottree().xinclude()", "getroottree"),
    "class_maker": ("type('P', (), {'__match_args__': ('__globals__',)})", "one argument"),
    "class_maker_unpacked": ("type(*ctx.allowed_domains)", "one argument"),
    "positional_pattern": (
        "match ctx:\n        case object(found):\n            pass",
        "positional",
    ),
    "new_page": ("ctx.page.context.new_page()", "context"),
    "own_route": ("ctx.page.route('**/*', print)", "route"),
    "set_domains": ("ctx.allowed_domains = ['evil.example']", "assigning"),
    "set_method": ("ctx.http.get = print", "assigning"),
    "fulfill_unpacked": ("ctx.page.fulfill(**{'path': 'x'})", "fulfill"),
    "unpacked": ("ctx.page.click('a', **{'timeout': 1})", "** arguments"),
    "path_argument": ("ctx.page.content(path='x')", "argument not allowed: path"),
    "har": ("ctx.page.new_context(record_har_path='x')", "new_context"),
    "cdp": ("ctx.page.context.browser.new_browser_cdp_session()", "new_browser_cdp_session"),
    "format_map": ("'{x}'.format_map(ctx)", "format_map"),
    "nested_format": ("'{0:{1._x}}'.format(1, ctx)", "format string"),
    "format_inside_javascript": ("ctx.page.evaluate(f\"{'{0._x}'.format(ctx)}\")", "format string"),
    "add_init_script": ("ctx.page.add_init_script('1')", "add_init_script"),
    "expose": ("ctx.page.expose_function('f', print)", "expose_function"),
}


@pytest.mark.parametrize("name", list(BYPASSES))
def test_bypasses_are_refused_by_name(name: str) -> None:
    statement, said = BYPASSES[name]
    violations = check_source(script("from bs4 import BeautifulSoup\n" + body(statement)))
    assert any(said in v for v in violations), violations


def test_meta_twice_syntax_errors_and_size() -> None:
    assert check_source(script(head=HEAD + f"META = {META}\n"))
    (message,) = check_source("def scrape(:\n")
    assert message.startswith("syntax error")
    assert check_source(script() + "# " + "x" * 61_000)
    with pytest.raises(GuardViolation) as error:
        ensure_safe("import os\n")
    assert error.value.code == "guard_violation"
    assert any("os" in v for v in error.value.violations)


def test_read_and_pin_meta() -> None:
    source = VALID["api"]
    assert read_meta(source)["slug"] == "a"
    spread = source.replace(
        '"allowed_domains": ["a.com"]}', '\n    "allowed_domains": ["a.com"],\n}'
    )
    for text in (source, spread):
        pinned = pin_meta(text, slug="acme", version=7)
        assert read_meta(pinned) == {**read_meta(source), "slug": "acme", "version": 7}
        assert "def scrape" in pinned
    assert pin_meta("def (", version=1) == "def ("
    assert pin_meta("X = 1\n", version=1) == "X = 1\n"


# --- what a loaded script can reach, whatever the static check missed ----------------------


def load(source: str) -> Any:
    return child.load_script(source, "script.py")["scrape"]


def test_the_allowed_imports_work_when_loaded() -> None:
    scrape = load(
        "from __future__ import annotations\n"
        "import json, re, typing\nimport urllib.parse\nimport lynxlib.scripts\n"
        "from urllib.parse import urljoin\nfrom bs4 import BeautifulSoup\n"
        "from typing import Any\nfrom lynxlib.scripts import Context\n"
        "def scrape(ctx):\n"
        "    soup = BeautifulSoup('<a href=x>t</a>', 'lxml')\n"
        "    link = urllib.parse.urljoin('http://a.com/', soup.a['href'])\n"
        "    word = re.sub(r'(t)', r'\\1\\1', soup.a.text)\n"
        "    assert lynxlib.scripts.Context is Context\n"
        "    return json.dumps([link, urljoin(link, 'y'), word, 'é'.encode('idna').decode()])\n"
    )
    assert json.loads(scrape(None)) == ["http://a.com/x", "http://a.com/y", "tt", "xn--9ca"]


@pytest.mark.parametrize(
    "statement",
    [
        "import os",
        "import lynxlib.scripts.executor",
        "from lynxlib.scripts import executor",
        "from typing import sys",
        "from typing import get_type_hints",
        "from typing import ForwardRef",
        "from bs4 import builder",
        "from re import _compiler",
    ],
)
def test_modules_hand_out_no_other_modules(statement: str) -> None:
    with pytest.raises(ImportError):
        load(f"def scrape(ctx):\n    {statement}\n")(None)


@pytest.mark.parametrize(
    "expression",
    ["typing.sys", "json.decoder", "lynxlib.scripts.executor", "getattr", "open", "eval"],
)
def test_loaded_scripts_lack_the_dangerous_names(expression: str) -> None:
    scrape = load(
        f"import json, typing\nimport lynxlib.scripts\ndef scrape(ctx):\n    return {expression}\n"
    )
    with pytest.raises((AttributeError, NameError)):
        scrape(None)


@pytest.mark.parametrize(
    "statement",
    [
        "type('P', (), {})",
        "type(type(1))('P', (), {})",
        "type(ctx)('https://b.test', ['b.test'], 'headless', None)",
        "type(ctx.http)(ctx)",
        "ctx.allowed_domains.append('b.test')",
        "ctx.settings.parse_raw",
    ],
)
def test_loaded_scripts_cannot_make_classes_or_widen_their_context(statement: str) -> None:
    scrape = load(f"def scrape(ctx):\n    {statement}\n")
    with pytest.raises((TypeError, AttributeError)):
        scrape(context())


def test_type_still_tells_values_apart() -> None:
    scrape = load(
        "def scrape(ctx):\n    assert isinstance('a', str) and type('a') is str\n"
        "    try:\n        1 // 0\n    except Exception as e:\n"
        "        return [type(e).__name__, type(ctx).__name__]\n"
    )
    assert scrape(context()) == ["ZeroDivisionError", "Context"]


# --- the kit ---------------------------------------------------------------------------------


def test_the_guard_knows_the_kit_names() -> None:
    assert set(lynxlib.scripts.__all__) == KIT_NAMES


@pytest.mark.parametrize(
    "module",
    ["lynxlib.deps", "lynxlib.scripts", "lynxlib.scripts.executor", "lynxlib.scripts.child"],
)
def test_importing_loads_no_playwright(module: str) -> None:
    code = f"import sys, {module}; sys.exit('playwright' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


def test_settings_are_part_of_the_apps() -> None:
    assert issubclass(Settings, ScriptSettings)


def context(**settings: Any) -> Context:
    return Context(
        "https://x.test", ["x.test"], "headless", ScriptSettings(sdk_request_delay_s=0, **settings)
    )


def test_http_keeps_to_the_allowed_domains_with_the_script_settings() -> None:
    with context(sdk_user_agent="agent/1") as ctx:
        assert ctx.http._client.headers["user-agent"] == "agent/1"
        with pytest.raises(lynxlib.scripts.FetchError, match="domain not allowed"):
            ctx.http.get("http://evil.example/x")


def test_the_browser_without_playwright_names_the_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    with context() as ctx:
        for use in (lambda: ctx.page, lambda: ctx.goto("https://x.test/")):
            with pytest.raises(ConfigError, match="uv sync --extra browser"):
                use()


def test_paginate_stops_on_repeats_and_at_the_limit() -> None:
    ctx = context()
    calls: list[int] = []

    def same(n: int) -> list[dict[str, Any]]:
        calls.append(n)
        return [{"a": 1}, {"b": 2}]

    assert len(ctx.paginate(same)) == 2
    assert calls == [1, 2, 3, 4, 5, 6]
    assert len(ctx.paginate(lambda n: [{"n": n}], max_pages=3)) == 3
    assert [i["n"] for i in ctx.paginate(lambda n: [{"n": n}], start=5, max_pages=2)] == [5, 6]
    wrap = [[{"j": 1}, {"j": 2}], [{"j": 3}]]  # past the last page it wraps to the first
    assert [i["j"] for i in ctx.paginate(lambda n: wrap[(n - 1) % 2])] == [1, 2, 3]
    shuffled = [[{"j": 1}, {"j": 2}], [{"j": 2}, {"j": 3}], [{"j": 1}, {"j": 3}], [{"j": 4}], []]
    assert [i["j"] for i in ctx.paginate(lambda n: shuffled[n - 1])] == [1, 2, 3, 4]


def test_abs_url_honours_the_pages_base_tag() -> None:
    ctx = context()
    page = "https://a.test/apps/items/results"
    soup = ctx.soup('<base href="https://a.test/apps/"><a href="items/1">x</a>')
    assert ctx.abs_url("items/1", page, soup=soup) == "https://a.test/apps/items/1"
    assert ctx.abs_url("items/1", page) == "https://a.test/apps/items/items/1"
    assert ctx.abs_url("/y") == "https://x.test/y"
    assert ctx.abs_url(None) is None


@pytest.mark.parametrize("workers", [1, 3])
def test_fetch_details_skips_what_is_ruled_out_and_tolerates_failure(workers: int) -> None:
    def fetch(item: dict[str, Any]) -> dict[str, Any]:
        if item["n"] == 2:
            raise RuntimeError("boom")
        return {"text": "t", "place": None, "tags": []}

    items = [{"n": 1}, {"n": 2}, {"n": 3}]
    out = context().fetch_details(items, fetch, workers=workers, only=lambda i: i["n"] < 3)
    assert out == [{"n": 1, "text": "t"}, {"n": 2}, {"n": 3}]


KIND: dict[str, Any] = {"schema_type": "Listing", "fields": ("description", "needs")}


def data(**entry: Any) -> str:
    block = json.dumps({"@type": "Listing", **entry})
    return f'<script type="application/ld+json">{block}</script>'


def test_page_description() -> None:
    read = context().page_description
    long = "More about the listing. " * 40
    both = data(description=long, needs=["Eight years of work"])
    assert "Eight years of work" in (read(both, **KIND) or "")
    teaser = f"<body><nav>Menu</nav><main>Page text</main>{data(description='Teaser.')}</body>"
    assert read(teaser, **KIND) == "Page text"
    plain = "<body><nav>Menu</nav><div>Body</div><footer>F</footer></body>"
    assert read(plain, **KIND) == "Body"
    assert read('<main>Page</main><div class="d">The one</div>', ".d", **KIND) == "The one"
    other = f"<main>Page text</main>{data(description=long)}"
    assert read(other, schema_type="Event", fields=("description",)) == "Page text"


def test_page_description_reads_data_a_script_fills_the_page_with() -> None:
    filled = {"data": {"title": "Expert", "text": "You bring four years in retail. " * 5}}
    html = f"<main></main><script>x = JSON.parse({json.dumps(json.dumps(filled))});</script>"
    assert "four years in retail" in (context().page_description(html, **KIND) or "")
    words = "The listing itself, described at length on the page. " * 20
    html = html.replace("<main></main>", f"<main>{words}</main>")
    got = context().page_description(html, **KIND) or ""
    assert got.startswith("The listing itself")
    assert "retail" not in got


HEADED: dict[str, Any] = {
    "schema_type": "Listing",
    "fields": {"description": "", "needs": "Needs"},
    "as_html": True,
}


def test_page_description_as_html_takes_all_the_selector_matches_once() -> None:
    html = (
        '<div class="d"><h2>R</h2><div class="d">inner</div></div><p>no</p><div class="d">k</div>'
    )
    assert context().page_description(html, ".d", **HEADED) == (
        '<div><h2>R</h2><div class="d">inner</div></div><div>k</div>'
    )


def test_page_description_as_html_reads_the_schema_data_under_its_headings() -> None:
    long = "<p>Build <b>things</b>.</p>" * 40
    read = context().page_description
    entry = {"needs": {"@type": "Need", "text": "Care"}, "other": "left out"}
    want = f"<div>{long}</div><h3>Needs</h3><div>Care</div>"
    assert read(data(description=long, **entry), **HEADED) == want
    escaped = long.replace("<", "&lt;").replace(">", "&gt;")
    assert read(data(description=escaped, **entry), **HEADED) == want


def test_page_description_as_html_falls_back_to_the_page_then_its_data() -> None:
    read = context().page_description
    long = "<p>More about the listing.</p>" * 40
    noise = "<nav>menu</nav><form>send</form><template>hidden</template>"
    assert read(f"<main>{noise}{long}</main>{data(description='short')}", **HEADED) == long
    text = "You bring four years in retail and an eye for detail. " * 2
    filled = json.dumps(json.dumps({"item": {"@type": "q" * 90, "a": text, "b": text}}))
    html = f"<main></main><script>x = JSON.parse({filled});</script>"
    assert read(html, **HEADED) == f"<div>{text}</div>"
    assert read(data(description="short"), **HEADED) == "<div>short</div>"
    assert read("", **HEADED) is None


def test_schema_data() -> None:
    read = context().schema_data
    assert read(data(title="A"), "Listing") == {"@type": "Listing", "title": "A"}
    assert read(data(title="A"), "Event") == {}
    graph = json.dumps({"@graph": [{"@type": "WebPage"}, {"@type": "Listing", "n": 1}]})
    broken = '<script type="application/ld+json">{oops</script>'
    html = f'{broken}<script type="application/ld+json">{graph}</script>'
    assert read(html, "Listing") == {"@type": "Listing", "n": 1}
    deep = "[" * 100_000
    assert read(f'<script type="application/ld+json">{deep}</script>', "Listing") == {}


def test_a_run_is_complete_unless_paging_met_its_limit() -> None:
    ctx = context()
    ctx.paginate(lambda n: [{"n": n}] if n < 3 else [])
    ctx.paginate(lambda n: [{"same": 1}])
    assert ctx.complete
    ctx.paginate(lambda n: [{"n": n}], max_pages=2)
    assert not ctx.complete


@pytest.mark.parametrize("workers", [1, 3])
def test_fetch_details_leaves_known_items_and_counts(workers: int) -> None:
    def fetch(item: dict[str, Any]) -> dict[str, Any]:
        if item.get("ref") == 2:
            raise RuntimeError("boom")
        return {"text": "t"}

    settings = ScriptSettings(sdk_request_delay_s=0)
    ctx = Context(
        "https://x.test", ["x.test"], "headless", settings, known=["1", "None"], known_key="ref"
    )
    out = ctx.fetch_details([{"ref": 1}, {"ref": 2}, {"ref": 3}, {"ref": None}], fetch, workers)
    assert out == [{"ref": 1}, {"ref": 2}, {"ref": 3, "text": "t"}, {"ref": None, "text": "t"}]
    assert (ctx.details, ctx.details_failed) == (3, 1)


@pytest.mark.parametrize(
    "host", ["com", "co.in", "127.0.0.1", "localhost", "https://a.com", "a b.com", ""]
)
def test_hosts_a_model_chose_must_be_a_sites(host: str) -> None:
    source = script(head=HEAD.replace('"a.com"', repr(host)))
    assert any("allowed_domains" in v for v in check_source(source, check_hosts=True)), host


@pytest.mark.parametrize("host", ["a.com", "www.a.co.in", "acme.github.io"])
def test_a_sites_own_host_passes(host: str) -> None:
    source = script(head=HEAD.replace('"a.com"', repr(host)))
    assert check_source(source, check_hosts=True) == []


def test_hosts_are_not_checked_unless_asked() -> None:
    assert check_source(script(head=HEAD.replace('"a.com"', '"com"'))) == []
