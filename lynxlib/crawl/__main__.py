"""The crawl's child process: an order as JSON on stdin, one marked reply line on stdout."""

from __future__ import annotations

import json
import sys

from lynxlib.core.log import configure_logging, get_logger
from lynxlib.crawl.run import RESULT_PREFIX, CrawlOrder
from lynxlib.crawl.spider import run

log = get_logger("crawl")


def main() -> int:
    out, sys.stdout = sys.stdout, sys.stderr  # a stray print must not pass for the reply
    reply: dict[str, object]
    try:
        order = CrawlOrder.model_validate_json(sys.stdin.buffer.read())
        configure_logging(order.log_level)
        reply = {"new": run(order)}
    except Exception as exc:
        log.error("crawl.failed", "Crawl failed", exc_info=exc)
        reply = {"error": str(exc) if type(exc).__name__ == "CrawlError" else repr(exc)}
    print(RESULT_PREFIX + json.dumps(reply), file=out, flush=True)
    return 0 if "new" in reply else 1


if __name__ == "__main__":
    sys.exit(main())
