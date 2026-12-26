"""Usage sinks: every LLM call reports its token counts here."""

from __future__ import annotations

from typing import TYPE_CHECKING

from lynxlib.core.log import get_logger
from lynxlib.llm.types import UsageRecord

if TYPE_CHECKING:  # SQLAlchemy stays out of an app that saves no usage
    from lynxlib.db import Database

log = get_logger("llm")


class LogUsageSink:
    async def record(self, rec: UsageRecord) -> None:
        log.info(
            "llm.usage",
            "LLM call finished",
            purpose=rec.purpose.value,
            model=rec.model,
            input_tokens=rec.input_tokens,
            output_tokens=rec.output_tokens,
            estimated_input_tokens=rec.estimated_input_tokens,
            ok=rec.ok,
            **({"cost": rec.cost} if rec.cost is not None else {}),
            **({"seconds": round(rec.seconds, 3)} if rec.seconds else {}),
        )


class MemoryUsageSink:
    def __init__(self) -> None:
        self.records: list[UsageRecord] = []

    async def record(self, rec: UsageRecord) -> None:
        self.records.append(rec)


class DbUsageSink:
    """Logs and persists each call to `llm_usage` in its own short transaction."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self._log = LogUsageSink()

    async def record(self, rec: UsageRecord) -> None:
        await self._log.record(rec)
        await self._db.background(self._write(rec))  # about 1 s on a remote database

    async def _write(self, rec: UsageRecord) -> None:
        from lynxlib.llm.models import LlmUsage

        try:
            async with self._db.session() as s, s.begin():
                s.add(
                    LlmUsage(
                        purpose=rec.purpose.value,
                        model=rec.model,
                        input_tokens=rec.input_tokens,
                        output_tokens=rec.output_tokens,
                        estimated_input_tokens=rec.estimated_input_tokens,
                        ok=rec.ok,
                        created_at=rec.at,
                    )
                )
        except Exception as exc:
            log.warning("llm.usage_not_saved", "Could not save LLM usage", error=repr(exc))
