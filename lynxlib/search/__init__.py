"""Searching the records that `lynxlib.records` stores: by filter, keyword and meaning.

A `queries.SearchType` says how one record type is searched, and `tools.search_tools` offers the
same searches to a model. Nothing is re-exported: the app settings import `search.settings`, which
must not bring tables with it.
"""
