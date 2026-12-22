"""Usage sinks: every LLM call reports its token counts here."""

from __future__ import annotations

from lynxlib.core.log import get_logger
from lynxlib.llm.types import UsageRecord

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
        )


class MemoryUsageSink:
    def __init__(self) -> None:
        self.records: list[UsageRecord] = []

    async def record(self, rec: UsageRecord) -> None:
        self.records.append(rec)
