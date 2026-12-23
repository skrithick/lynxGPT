"""Scraped records, kept in a table that the app defines.

The app's model takes its columns from `mixins`, and one `record.RecordType` says what is particular
to it. Nothing is re-exported: the app settings import `records.settings`, which must not bring the
tables with it.
"""
