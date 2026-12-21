from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, status
from starlette.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware

from .routers import auth, users, partners, cameras, zones, admin, analytics, sources, occupancy, forecasts, routing, weather
from .routers import attempts, metrics
from .database import engine
from .request_logging import install_request_logging
from .services.detection_exports import start_export_worker


@asynccontextmanager
async def lifespan(app: FastAPI):
    if engine.dialect.name != "postgresql":
        yield
        return
    stop, worker = start_export_worker(engine)
    try:
        yield
    finally:
        stop.set()
        await run_in_threadpool(worker.join, 5)

# ---------------------------------------------------------------------------
# Приложение
# ---------------------------------------------------------------------------

app = FastAPI(
    title="ParkTrack API",
    version="1.0.0",
    description="Smart Parking API — MVP",
    lifespan=lifespan,
)

# ---------------------------------------------------------------------------
# CORS
# ---------------------------------------------------------------------------

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://swagger.parktrack.app",
        "https://swagger.dev.parktrack.app",
        "https://labeler.parktrack.app",
        "https://admin.parktrack.app",
        "https://parktrack.app",
        "https://dev.parktrack.app",
        "https://admin.dev.parktrack.app",
        "https://m.parktrack.app",
        "http://localhost:5173",
        "http://127.0.0.1:5173"
    ],
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "Content-Disposition",
        "X-Request-ID",
        "X-Detection-Run-Id",
        "X-Snapshot-Captured-At",
        "X-Snapshot-Variant",
    ],
    allow_credentials=True,
)
install_request_logging(app)

# ---------------------------------------------------------------------------
# Роутеры. Все пути идут под /api/v1 согласно контракту.
# ---------------------------------------------------------------------------

PREFIX = "/api/v1"

app.include_router(auth.router,     prefix=PREFIX)
app.include_router(users.router,    prefix=PREFIX)
app.include_router(partners.router, prefix=PREFIX)
app.include_router(metrics.router)
app.include_router(attempts.router, prefix=PREFIX)
app.include_router(cameras.router,  prefix=PREFIX)
app.include_router(zones.router,    prefix=PREFIX)
app.include_router(admin.router,    prefix=PREFIX)
app.include_router(analytics.router,prefix=PREFIX)
app.include_router(sources.router,  prefix=PREFIX)
app.include_router(occupancy.router,prefix=PREFIX)
app.include_router(forecasts.router,prefix=PREFIX)
app.include_router(routing.router,  prefix=PREFIX)
app.include_router(weather.router,  prefix=PREFIX)


# ---------------------------------------------------------------------------
# System эндпоинты (без prefix — они были и раньше)
# ---------------------------------------------------------------------------

from .database import get_db
from sqlalchemy.orm import Session
from fastapi import Depends
from typing import Annotated


@app.get("/api/v1/health", tags=["System"])
def health(db: Annotated[Session, Depends(get_db)]):
    try:
        from sqlalchemy import text
        db.execute(text("SELECT 1"))
        db_status = "connected"
        api_status = "healthy"
    except Exception:
        db_status = "disconnected"
        api_status = "degraded"

        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"status": api_status, "database": db_status})
    return {"status": api_status, "database": db_status}


@app.get("/api/v1/version", tags=["System"])
def version():
    return {"api_version": "1.0"}
