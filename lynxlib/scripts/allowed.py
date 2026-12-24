"""Every attribute name a script may use. What is not here is refused, on any object.

A name is allowed wherever it occurs, so each must be harmless on everything a script can
hold. Before adding one, check which objects have it and where it leads.
"""

from __future__ import annotations

import json
import re
from urllib import parse

_VALUES = (str, bytes, int, float, list, dict, set, frozenset, tuple, re.Pattern, re.Match)
_URLS = (
    parse.DefragResult,
    parse.ParseResult,
    parse.SplitResult,
    parse.DefragResultBytes,
    parse.ParseResultBytes,
    parse.SplitResultBytes,
)


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


_PYTHON = (
    frozenset(n for kind in (*_VALUES, *_URLS) for n in dir(kind) if not n.startswith("_"))
    # `format_map` reads keys a caller chooses; `mro` leads to other classes
    - {"format_map", "mro"}
) | _words("__name__ _asdict _fields _replace")  # the last three: named tuples

_MODULES = (
    frozenset(json.__all__)
    | frozenset(re.__all__)
    | frozenset(parse.__all__)
    # json's decoder and errors, and `urllib.parse` and `lynxlib.scripts` written in full
    | _words("decode encode iterencode raw_decode msg doc pos lineno colno parse scripts")
    | _words(
        "annotations Any Callable Dict Final Iterable Iterator List Literal Mapping NamedTuple "
        "NotRequired Optional Required Sequence Set Tuple TypedDict Union cast"
    )
)

# The kit's names, the public methods of `Context`, `Response` and `ctx.http`, and errors.
_KIT = _words(
    "BlockedError Context FetchError HttpError Response UnreachableError "
    "abs_url allowed_domains clean click_until_gone close fetch_details frame_url goto html http "
    "log mode "
    "page page_description paginate schema_data scroll_until_stable site_url soup wait_for_items "
    "wait_for_text "
    "content content_type encoding headers http_version json status text url "
    "get get_json post post_json "
    "args code message"
)

# bs4: moving about a document, reading it and editing it. Not `builder` or `css`, which lead
# to lxml and soupsieve.
_SOUP = _words(
    "BeautifulSoup NavigableString Tag "
    "name attrs string strings stripped_strings get_text get_attribute_list has_attr "
    "find find_all find_next find_all_next find_previous find_all_previous find_next_sibling "
    "find_next_siblings find_previous_sibling find_previous_siblings find_parent find_parents "
    "select select_one parent parents children contents descendants next_sibling "
    "previous_sibling next_siblings previous_siblings next_element previous_element "
    "next_elements previous_elements decompose extract unwrap wrap replace_with insert_before "
    "insert_after new_tag new_string prettify decode_contents "
    # a child tag by its name
    "a abbr address article aside b body br button caption dd div dl dt em footer form h1 h2 "
    "h3 h4 h5 h6 head header i img input label li main meta nav ol option p section small "
    "span strong sup table tbody td tfoot th thead time title tr u ul"
)

# Playwright's Page, Locator, Frame, Keyboard, Mouse and Response: reading and clicking. Not
# the context or browser, requests, routes, new pages, CDP, scripts added to pages, event
# handlers, or anything that reads or writes a file.
_BROWSER = _words(
    "goto reload go_back go_forward url title content frames main_frame frame frame_locator "
    "child_frames parent_frame locator query_selector query_selector_all get_by_alt_text "
    "get_by_label get_by_placeholder get_by_role get_by_test_id get_by_text get_by_title "
    "wait_for_selector wait_for_timeout wait_for_load_state wait_for_function wait_for_url "
    "wait_for evaluate evaluate_all eval_on_selector eval_on_selector_all expect_response "
    "value set_viewport_size viewport_size "
    "first last nth count all filter and_ or_ click dblclick fill type press check uncheck "
    "hover focus tap select_option dispatch_event scroll_into_view_if_needed "
    "inner_text inner_html text_content all_inner_texts all_text_contents get_attribute "
    "input_value is_visible is_enabled is_checked "
    "keyboard mouse down up insert_text move wheel "
    "ok body"
)

ALLOWED_ATTRS = _PYTHON | _MODULES | _KIT | _SOUP | _BROWSER
