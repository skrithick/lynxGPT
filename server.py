"""The web server: one process that mounts the apps. Importing it connects to nothing."""

from __future__ import annotations

from pathlib import Path

import uvicorn
from fastapi.responses import RedirectResponse

from jobs import operations as jobs_operations
from jobs.app import Jobs
from jobs.routes import router as jobs_router
from jobs.trackers import new_jobs
from lynxlib.accounts.routes import router as accounts_router
from lynxlib.alerts.routes import router as inbox_router
from lynxlib.deps import Settings, build_deps
from lynxlib.web.app import create_app
from lynxlib.web.pages import SHARED, Pages
from nitt import operations as nitt_operations
from nitt.app import build_nitt
from nitt.inbox import new_notices
from nitt.routes import router as nitt_router

# Without a database it still starts, so that /api/health can say what is missing.
deps = build_deps(Settings(auth_email_domains=["nitt.edu"]), database_optional=True)
nitt = build_nitt(deps)  # accounts and jobs are in the database of `deps`
jobs = Jobs(deps)
app = create_app(
    deps,
    mounts=[
        ("auth", accounts_router()),
        ("nitt", nitt_router(nitt)),
        ("jobs", jobs_router(jobs)),
        ("notifications", inbox_router({"nitt": new_notices(nitt), "jobs": new_jobs(jobs)})),
    ],
    databases={} if nitt.deps.db is deps.db else {"nitt": nitt.deps.db},
    gauges={
        "jobs.search": lambda: jobs_operations.sizes(jobs),
        "nitt.content": lambda: nitt_operations.sizes(nitt),
    },
)
HERE = Path(__file__).parent
app.mount("/ui", Pages(SHARED))
app.mount("/jobs", Pages(HERE / "jobs" / "web"))
app.mount("/nitt", Pages(HERE / "nitt" / "web"))


@app.get("/", include_in_schema=False)
def home() -> RedirectResponse:
    return RedirectResponse("/jobs/")


if __name__ == "__main__":
    # Both off: see `lynxlib.web` in docs/lynxlib/foundations.md.
    uvicorn.run(app, host="127.0.0.1", port=8000, proxy_headers=False, log_config=None)
