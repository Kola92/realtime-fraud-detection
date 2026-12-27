"""The demo process: the API on the event loop, the scorer and producer in threads (ADR-015 D1).

A thread that ends unexpectedly stops the whole process with a non-zero status, so Render
restarts it, instead of leaving a dashboard that answers /health and never updates (the review,
2B). Shutdown stops the producer, then the scorer, which releases the lease.
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

from fastapi import FastAPI

from fraudsvc.api.app import create_app
from fraudsvc.core.settings import Settings
from fraudsvc.demo.roles import DemoRoles

log = logging.getLogger(__name__)

WATCH_EVERY_S = 1.0


class ProcessState:
    """Shared between the watcher and main(): the server to stop, and the exit status."""

    def __init__(self) -> None:
        self.server = None  # a uvicorn.Server, set once it exists
        self.exit_code = 0


async def watch(roles: DemoRoles, state: ProcessState, every_s: float = WATCH_EVERY_S) -> None:
    while True:
        await asyncio.sleep(every_s)
        error = roles.failure()
        if error is not None:
            log.error("a demo thread ended unexpectedly (%r); stopping the process", error)
            state.exit_code = 1
            if state.server is not None:
                state.server.should_exit = True
            return


def demo_app(settings: Settings, roles: DemoRoles, state: ProcessState, **app_options) -> FastAPI:
    app = create_app(settings, scorer_ready=roles.lease_held.is_set, **app_options)
    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(a: FastAPI) -> AsyncIterator[None]:
        async with inner(a):
            roles.start()
            watcher = asyncio.create_task(watch(roles, state))
            try:
                yield
            finally:
                watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher
                await asyncio.to_thread(roles.stop)

    app.router.lifespan_context = lifespan
    app.state.roles = roles
    return app
