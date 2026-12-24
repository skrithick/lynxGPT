"""Everything the app's operations work with, in one object."""

from __future__ import annotations

from jobs.index import JobSource
from jobs.query import JOBS
from jobs.settings import JobSettings
from lynxlib.deps import Deps
from lynxlib.search.local import LocalIndex


class Jobs:
    """Building it connects to nothing. The index holds no jobs until `operations.serve` runs."""

    def __init__(self, deps: Deps, settings: JobSettings | None = None) -> None:
        self.deps = deps
        self.settings = settings or JobSettings()
        self.source = JobSource()
        self.index = LocalIndex(self.settings.jobs_index_path, JOBS, deps.clock)
