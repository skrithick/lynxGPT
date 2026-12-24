"""The web server: one process that mounts the apps. Importing it connects to nothing."""

from __future__ import annotations

import uvicorn

from lynxlib.deps import Settings, build_deps
from lynxlib.web.app import create_app
from nitt.app import Nitt
from nitt.routes import router

# Without a database it still starts, so that /api/health can say what is missing.
deps = build_deps(Settings(), database_optional=True)
app = create_app(deps, mounts=[("nitt", router(Nitt(deps)))])

if __name__ == "__main__":
    # Both off: see `lynxlib.web` in docs/lynxlib/foundations.md.
    uvicorn.run(app, host="127.0.0.1", port=8000, proxy_headers=False, log_config=None)
