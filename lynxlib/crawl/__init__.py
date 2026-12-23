"""Crawling a site: its rules as plain data, the sitemap file and `crawl_site`."""

from lynxlib.crawl.rules import (
    CrawlRules,
    Relevance,
    classify,
    drop_reason,
    fill_prompt,
    is_pdf,
    normalize,
    parse_label,
)
from lynxlib.crawl.run import CrawlError, CrawlResult, crawl_site
from lynxlib.crawl.settings import CrawlSettings
from lynxlib.crawl.sitemap import SitemapEntry, read_sitemap, write_sitemap

__all__ = [
    "CrawlError",
    "CrawlResult",
    "CrawlRules",
    "CrawlSettings",
    "Relevance",
    "SitemapEntry",
    "classify",
    "crawl_site",
    "drop_reason",
    "fill_prompt",
    "is_pdf",
    "normalize",
    "parse_label",
    "read_sitemap",
    "write_sitemap",
]
