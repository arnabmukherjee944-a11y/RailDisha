"""FastAPI application entry point.

    uvicorn backend.main:app --reload
or  python -m backend.main
"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .api import routes, ws
from .config import ROOT, SIM_TICK_S
from .services.control import ControlCenter

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
log = logging.getLogger("rail-dss")

FRONTEND = ROOT / "frontend"


@asynccontextmanager
async def lifespan(app: FastAPI):
    center = ControlCenter()
    app.state.cc = center
    loop = asyncio.get_running_loop()
    log.info("loading nationwide DataMeet catalog ...")
    stats = await loop.run_in_executor(None, center.load)
    log.info("catalog ready: %s", stats)

    # No section is opened here, by env var or otherwise. The controller picks
    # one; until then the runtime holds only the nationwide catalog.
    task = asyncio.create_task(center.sim_loop(SIM_TICK_S))
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Railway Section Decision Support",
              version="1.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"],
                   allow_headers=["*"])
app.include_router(routes.router)
app.include_router(ws.router)


@app.get("/")
def index():
    idx = FRONTEND / "index.html"
    if idx.exists():
        return FileResponse(idx)
    return JSONResponse({"service": "Railway Section DSS",
                         "docs": "/docs", "api": "/api/health"})


if FRONTEND.exists():
    app.mount("/static", StaticFiles(directory=FRONTEND), name="static")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.main:app", host="127.0.0.1",
                port=int(os.environ.get("PORT", "8000")), reload=False)
