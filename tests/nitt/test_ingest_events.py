"""What a run sends to monitoring: one event per run, also for a run that is stopped."""

from __future__ import annotations

from pathlib import Path

import pytest
from ingest_fakes import World, page, paragraph

from lynxlib.db import Database
from lynxlib.fetch import FetchError
from lynxlib.telemetry import MemoryTelemetry
from nitt.ingest import INGEST_EVENT, ingest_notices
from nitt.rules import NOTICES_URL


@pytest.fixture
def world(db: Database, tmp_path: Path) -> World:
    return World(db, tmp_path)


async def test_a_run_is_sent_with_its_counts(world: World) -> None:
    world.site.notices(world.site.put("/n/1", page(paragraph("fees"), "Fees")))
    nitt, telemetry = world.nitt(), MemoryTelemetry()
    nitt.deps.telemetry = telemetry
    await ingest_notices(nitt)
    (sent,) = telemetry.named(INGEST_EVENT)
    assert (sent["table"], sent["status"], sent["new"]) == ("notice", "ok", 1)
    assert "error_type" not in sent and sent["duration_s"] == 0.0


async def test_a_stopped_run_is_sent_with_the_kind_of_failure(world: World) -> None:
    world.site.put(NOTICES_URL, "broken", status=503)
    nitt, telemetry = world.nitt(), MemoryTelemetry()
    nitt.deps.telemetry = telemetry
    with pytest.raises(FetchError):
        await ingest_notices(nitt)
    (sent,) = telemetry.named(INGEST_EVENT)
    assert (sent["status"], sent["error_type"]) == ("failed", "upstream_error")
