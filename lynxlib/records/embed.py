"""Embeddings of stored records, made after a sync commits: failures are logged, never raised.

A row is embedded when it has a vector, `embed_hash` matches its text and `embedded_with` is the
current `LLMClient.embed_id`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Text, any_, bindparam, select, update
from sqlalchemy.dialects.postgresql import ARRAY

from lynxlib.core.errors import ConfigError, LLMBudgetError, LLMCallError, LLMDisabledError
from lynxlib.core.log import get_logger
from lynxlib.db import Database
from lynxlib.llm import LLMClient
from lynxlib.records.record import RecordType, embed_hash_of, embeddable, lock_table
from lynxlib.registry.models import Site
from lynxlib.retrieval.models import EMBED_DIM

log = get_logger("records")

# Rows embedded and then stored together, and read together by a backfill.
BATCH = 50


@dataclass
class EmbedOutcome:
    embedded: int = 0
    skipped: str | None = None  # why it stopped: "llm_disabled" or "llm_error"


async def _store(
    db: Database,
    llm: LLMClient,
    kind: RecordType,
    rows: Sequence[Mapping[str, Any]],
    out: EmbedOutcome,
) -> None:
    """Embed the rows and store the vectors, counting them in `out`."""
    texts = [kind.embed_text(r) for r in rows]
    try:
        vectors = await llm.embed(texts, task="document")
    except LLMBudgetError as exc:
        if len(rows) > 1:  # halve until the ones too large are alone, and embed the rest
            half = len(rows) // 2
            await _store(db, llm, kind, rows[:half], out)
            await _store(db, llm, kind, rows[half:], out)
        else:
            log.warning(
                "embed.too_large",
                "A record is too large to embed",
                record_id=rows[0]["id"],
                error=exc.message,
            )
        return
    if any(len(v) != EMBED_DIM for v in vectors):
        raise ConfigError(
            f"the embedding model returned vectors of another size than the table holds; "
            f"set LLM_EMBED_DIM={EMBED_DIM}"
        )
    table = kind.table
    ids = bindparam("ids", [r["id"] for r in rows], type_=ARRAY(Text))
    async with db.session() as s, s.begin():
        await lock_table(s, table)  # no sync changes the rows between this read and the writes
        query = embeddable(table).where(table.c.id == any_(ids)).with_for_update()
        current = {r["id"]: kind.embed_text(r) for r in (await s.execute(query)).mappings()}
        # Not the rows that changed or went while their old text was being embedded.
        writes = [
            {"b_id": row["id"], "b_vector": vector, "b_hash": embed_hash_of(text)}
            for row, text, vector in zip(rows, texts, vectors, strict=True)
            if current.get(row["id"]) == text
        ]
        if writes:
            statement = (
                update(table)
                .where(table.c.id == bindparam("b_id"))
                .values(
                    embedding=bindparam("b_vector"),
                    embed_hash=bindparam("b_hash"),
                    embedded_with=llm.embed_id,
                )
            )
            await s.execute(statement, writes)
    out.embedded += len(writes)


async def _embed_batches(
    db: Database,
    llm: LLMClient,
    kind: RecordType,
    rows: Sequence[Mapping[str, Any]],
    out: EmbedOutcome,
) -> None:
    """Store each batch as it returns, so a failure such as a spent daily quota keeps the others."""
    for i in range(0, len(rows), BATCH):
        try:
            await _store(db, llm, kind, rows[i : i + BATCH], out)
        except LLMDisabledError:
            log.info("embed.skipped", "embedding skipped: LLM calls are disabled")
            out.skipped = "llm_disabled"
            return
        except LLMCallError as exc:
            log.warning("embed.failed", "embedding failed; rows keep old vectors", error=str(exc))
            out.skipped = "llm_error"
            return


async def embed_records(
    db: Database, llm: LLMClient, kind: RecordType, ids: Sequence[str]
) -> EmbedOutcome:
    """Embed the given records and store their vectors."""
    out = EmbedOutcome()
    if not ids:
        return out
    wanted = bindparam("ids", list(ids), type_=ARRAY(Text))
    query = embeddable(kind.table).where(kind.table.c.id == any_(wanted))
    async with db.read() as s:
        rows = (await s.execute(query)).mappings().all()
    await _embed_batches(db, llm, kind, rows, out)
    log.info("embed.done", "Records embedded", embedded=out.embedded)
    return out


async def backfill_embeddings(
    db: Database,
    llm: LLMClient,
    kind: RecordType,
    *,
    site: str | None = None,
    limit: int | None = None,
) -> EmbedOutcome:
    """Embed the active records that have no vector, or a stale one.

    `site` is a slug, to do one site only; `limit` is the most records to try.
    """
    table = kind.table
    wanted = embeddable(table).where(table.c.is_active).order_by(table.c.id).limit(BATCH)
    if site is not None:
        wanted = wanted.where(table.c.site_id.in_(select(Site.id).where(Site.slug == site)))
    out = EmbedOutcome()
    left = limit
    last = ""
    while out.skipped is None and (left is None or left > 0):
        # Onwards by id, so a row that cannot be embedded is passed over, not tried forever.
        async with db.read() as s:
            rows = (await s.execute(wanted.where(table.c.id > last))).mappings().all()
        if not rows:
            break
        last = rows[-1]["id"]
        stale = [
            r
            for r in rows
            if r["no_vector"]
            or r["embedded_with"] != llm.embed_id
            or r["embed_hash"] != embed_hash_of(kind.embed_text(r))
        ]
        if left is not None:
            stale = stale[:left]
            left -= len(stale)
        await _embed_batches(db, llm, kind, stale, out)
    log.info("embed.backfilled", "Backfill done", embedded=out.embedded, skipped=out.skipped)
    return out
