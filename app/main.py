from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app import db
from app.scheduler import start_scheduler, stop_scheduler

WEB = Path(__file__).parent / "web"


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        db.init_engine()
        # Configure app logger: emit INFO to stderr with timestamp/level/name format
        # propagate=False to avoid duplicating uvicorn's own handlers
        app_logger = logging.getLogger("app")
        if not app_logger.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
            app_logger.addHandler(handler)
            app_logger.setLevel(logging.INFO)
            app_logger.propagate = False
        sched = start_scheduler()
        try:
            yield
        finally:
            stop_scheduler(sched)

    app = FastAPI(title="swisswealth", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.mount("/static", StaticFiles(directory=WEB / "static"), name="static")

    from app.web.routes import router

    app.include_router(router)
    return app
