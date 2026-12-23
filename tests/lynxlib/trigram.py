"""pg_trgm, or a stand-in for it where the server has none.

Keyword search uses `similarity`, `word_similarity`, `%` and `%>`. The stand-in follows the
documented rules of pg_trgm: words of letters and digits, lowercased, padded with two spaces before
and one after; the set of their trigrams; shared over all; thresholds 0.3 and 0.6. It is made inside
the test's transaction, so it goes with it. It has no indexes and nothing of pg_trgm's speed.
A server named by TEST_DATABASE_URL gets no stand-in: there the tests are to run on pg_trgm.
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy.exc import DBAPIError

from lynxlib.db import Database

_STAND_IN = (
    """
    CREATE FUNCTION trgm_list(value text) RETURNS text[] LANGUAGE sql IMMUTABLE AS $$
        SELECT coalesce(array_agg(substr('  ' || w.word || ' ', i, 3) ORDER BY w.n, i), '{}')
        FROM regexp_split_to_table(lower(value), '[^[:alnum:]]+')
            WITH ORDINALITY AS w(word, n),
            generate_series(1, length(w.word) + 1) AS i
        WHERE w.word <> ''
    $$
    """,
    """
    CREATE FUNCTION similarity(a text, b text) RETURNS real LANGUAGE sql IMMUTABLE AS $$
        WITH x AS (SELECT DISTINCT unnest(trgm_list(a)) AS t),
             y AS (SELECT DISTINCT unnest(trgm_list(b)) AS t)
        SELECT coalesce(count(*) FILTER (WHERE x.t IS NOT NULL AND y.t IS NOT NULL)::real
                        / nullif(count(*), 0), 0)::real
        FROM x FULL JOIN y ON x.t = y.t
    $$
    """,
    # The best match between the query's trigrams and any unbroken run of the text's.
    """
    CREATE FUNCTION word_similarity(query text, value text) RETURNS real
    LANGUAGE sql IMMUTABLE AS $$
        WITH q AS (SELECT ARRAY(SELECT DISTINCT unnest(trgm_list(query))) AS a),
             v AS (SELECT trgm_list(value) AS a)
        SELECT coalesce(max(run.score), 0)::real FROM (
            SELECT count(DISTINCT t) FILTER (WHERE t = ANY(q.a))::real
                   / nullif(cardinality(q.a)
                            + count(DISTINCT t) FILTER (WHERE t <> ALL(q.a)), 0) AS score
            FROM q, v,
                 generate_series(1, cardinality(v.a)) AS i,
                 generate_series(i, cardinality(v.a)) AS j,
                 unnest(v.a[i:j]) AS t
            GROUP BY q.a, i, j
        ) AS run
    $$
    """,
    """
    CREATE FUNCTION trgm_similar(a text, b text) RETURNS boolean LANGUAGE sql IMMUTABLE AS
        $$ SELECT similarity(a, b) >= 0.3 $$
    """,
    """
    CREATE FUNCTION trgm_has_word(value text, query text) RETURNS boolean
    LANGUAGE sql IMMUTABLE AS $$ SELECT word_similarity(query, value) >= 0.6 $$
    """,
    "CREATE OPERATOR % (LEFTARG = text, RIGHTARG = text, FUNCTION = trgm_similar)",
    "CREATE OPERATOR %> (LEFTARG = text, RIGHTARG = text, FUNCTION = trgm_has_word)",
)


async def ensure_trigram(db: Database) -> str:
    """Which one the test runs on: "pg_trgm" or "stand-in"."""
    try:
        async with db.session() as s, s.begin():
            await (await s.connection()).exec_driver_sql("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        return "pg_trgm"
    except DBAPIError as exc:
        if os.environ.get("TEST_DATABASE_URL"):
            pytest.fail(f"pg_trgm cannot be created on the TEST_DATABASE_URL server: {exc.orig}")
        async with db.session() as s, s.begin():
            conn = await s.connection()
            for statement in _STAND_IN:
                await conn.exec_driver_sql(statement)
        return "stand-in"


@pytest.fixture
async def trigram(db: Database) -> str:
    return await ensure_trigram(db)
