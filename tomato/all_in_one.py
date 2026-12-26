"""Every HTTP service behind one port, for single-container hosts. Same code as the split deployment.

The worker still runs as its own process, so trace writes and evals never share the gateway's event loop.
Run: uvicorn tomato.all_in_one:app
"""

import asyncio
import contextlib
import logging
import sys

from . import mcp_server
from .agent.app import app as agent
from .control.app import app as control
from .gateway.app import app as gateway

log = logging.getLogger("tomato.all")
GATEWAY_PATHS = ("/v1/", "/api/eval/", "/healthz", "/readyz", "/metrics")


async def _worker():
    while True:
        p = await asyncio.create_subprocess_exec(sys.executable, "-m", "tomato.workers.main")
        try:
            log.error("worker exited with %s, restarting", await p.wait())
        except asyncio.CancelledError:
            p.terminate()
            await p.wait()
            raise
        await asyncio.sleep(3)


@contextlib.asynccontextmanager
async def _lifespan():
    async with contextlib.AsyncExitStack() as stack:
        for a in (gateway, control, agent):
            await stack.enter_async_context(a.router.lifespan_context(a))
        await stack.enter_async_context(mcp_server.app.lifespan())
        task = asyncio.create_task(_worker())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        await receive()
        async with _lifespan():
            await send({"type": "lifespan.startup.complete"})
            await receive()
        await send({"type": "lifespan.shutdown.complete"})
        return
    path = scope.get("path", "/")
    if path.startswith(GATEWAY_PATHS):
        target = gateway
    elif path.startswith("/agent"):
        target = agent
    elif path.startswith("/mcp"):
        target = mcp_server.app
    else:
        target = control
    await target(scope, receive, send)
