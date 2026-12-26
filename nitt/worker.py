"""The long-running worker: looks for new notices again and again."""

from __future__ import annotations

from lynxlib.core.errors import LLMCallError, LynxError
from lynxlib.core.log import bind, get_logger
from lynxlib.core.repeat import repeat
from nitt import operations
from nitt.app import Nitt

log = get_logger("nitt.worker")

AFTER_FAILURE_S = 1800.0  # or the usual pace, if that is shorter


async def update(nitt: Nitt) -> bool:
    """One look at the notices. True if it failed, or another update was running."""
    try:
        await operations.update_notices(nitt)
    except Exception as exc:  # the network, the site or the database may be away for a while
        # The text of any other error can quote a key or a database URL.
        if isinstance(exc, LLMCallError):
            reason = exc.code
        else:
            reason = str(exc) if isinstance(exc, LynxError) else type(exc).__name__
        log.warning("worker.notices_failed", "The notices were not updated", error=reason)
        return True
    return False


async def work(nitt: Nitt) -> None:
    """Update the notices now, then for ever at the pace of the settings."""
    every_s = nitt.settings.nitt_notices_every_minutes * 60.0
    with bind(app="nitt"):  # for monitoring
        log.info("worker.started", "Looking for new notices", every_s=every_s)
        await repeat("notices", every_s, lambda: update(nitt), rest_s=min(AFTER_FAILURE_S, every_s))
