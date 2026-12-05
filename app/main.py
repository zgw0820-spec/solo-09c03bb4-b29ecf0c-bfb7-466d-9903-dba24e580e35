"""FastAPI 取档页与 JSON API。

启动：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
容器：docker compose up --build（见 docker-compose.yml）。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import Settings
from .manager import ConflictError, NotFoundError, RetrievalManager


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        manager = RetrievalManager(settings)
        app.state.settings = settings
        app.state.manager = manager
        await manager.start()
        try:
            yield
        finally:
            await manager.aclose()

    app = FastAPI(
        title="台架诊断盒 · CAN 取档台",
        version="1.0.0",
        description=(
            "同一条虚拟经典 CAN 总线上的两台模拟控制器；"
            "ISO-TP 多帧收包 + 流控；两路共享 256B 接收额度；"
            "超时/序号不符仅终止本路并归还额度。"
        ),
        lifespan=lifespan,
    )

    app.mount(
        "/static",
        StaticFiles(directory=str(settings.web_dir)),
        name="static",
    )

    def manager() -> RetrievalManager:
        return app.state.manager

    # ------------------------------------------------------------- page
    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(str(Path(settings.web_dir) / "index.html"))

    # ------------------------------------------------------------- meta
    @app.get("/api/health")
    async def health() -> dict:
        mgr: RetrievalManager = manager()
        return {
            "ok": True,
            "service": "can-bench-retrieval",
            "quota_total": settings.quota_total,
            "bus_frames": mgr.bus.frame_count if mgr.bus else 0,
            "channels": ["A", "B"],
        }

    @app.get("/api/config")
    async def get_config() -> dict:
        return {
            "quota_total": settings.quota_total,
            "frame_timeout": settings.frame_timeout,
            "stmin_ms": settings.stmin_ms,
            "flush_threshold": settings.flush_threshold,
            "frame_bus_time_ms": settings.frame_bus_time_ms,
            "status_period_ms": settings.status_period_ms,
            "status_backlog_policy": settings.status_backlog_policy,
            "record_targets": {"A": settings.record_target_a, "B": settings.record_target_b},
            "channels": [
                {
                    "cid": s.cid,
                    "title": s.title,
                    "controller_name": s.controller_name,
                    "request_id": s.request_id_hex,
                    "response_id": s.response_id_hex,
                    "record_target": s.record_target,
                }
                for s in manager().channels.values()
            ],
        }

    # ------------------------------------------------------------- overview
    @app.get("/api/overview")
    async def overview() -> dict:
        return manager().overview()

    @app.get("/api/bus/frames")
    async def bus_frames(
        after: int = Query(0, ge=0),
        limit: int = Query(200, ge=1, le=500),
    ) -> dict:
        return {"frames": manager().bus_frames(after=after, limit=limit)}

    # ------------------------------------------------------------- operations
    @app.post("/api/channels/{cid}/start")
    async def start_channel(cid: str) -> dict:
        try:
            return await manager().start_channel(cid.upper())
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/start-all")
    async def start_all() -> dict:
        started = await manager().start_all()
        return {"started": started, "overview": manager().overview()}

    @app.post("/api/channels/{cid}/reset")
    async def reset_channel(cid: str) -> dict:
        try:
            return await manager().reset_channel(cid.upper())
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/reset-all")
    async def reset_all() -> dict:
        await manager().reset_all()
        return {"ok": True, "overview": manager().overview()}

    @app.post("/api/channels/{cid}/fault/{mode}")
    async def inject_fault(cid: str, mode: str) -> dict:
        cid = cid.upper()
        if mode not in ("stall", "seq"):
            raise HTTPException(status_code=400, detail="mode 仅支持 stall（断流）或 seq（序号错误）")
        try:
            return manager().trigger_fault(cid, mode)
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # ------------------------------------------------------------- load drill
    @app.get("/api/load-drill")
    async def load_drill() -> dict:
        return manager().load_drill_snapshot()

    @app.post("/api/load-drill/config")
    async def configure_load_drill(payload: dict | None = None) -> dict:
        payload = payload or {}
        try:
            return manager().configure_load_drill(
                frame_bus_time_ms=payload.get("frame_bus_time_ms"),
                period_ms=payload.get("period_ms"),
                policy=payload.get("policy"),
            )
        except ConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/load-drill/start")
    async def start_status_frames() -> dict:
        return manager().start_status_node()

    @app.post("/api/load-drill/stop")
    async def stop_status_frames() -> dict:
        return await manager().stop_status_node()

    # ------------------------------------------------------------- downloads
    @app.get("/api/channels/{cid}/download")
    async def download_channel(cid: str) -> FileResponse:
        cid = cid.upper()
        if cid not in manager().channels:
            raise HTTPException(status_code=404, detail=f"未知通道: {cid}（可用 A/B）")
        try:
            path = manager().channel_record_path(cid)
        except NotFoundError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        session = manager().sessions[cid]
        return FileResponse(
            str(path),
            filename=session.record_name,
            media_type="text/plain; charset=utf-8",
        )

    @app.get("/api/records")
    async def list_records() -> dict:
        return {"records": manager().list_records()}

    @app.get("/api/records/{name}/download")
    async def download_record(name: str) -> FileResponse:
        try:
            path = manager().resolve_record(name)
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return FileResponse(str(path), filename=path.name, media_type="text/plain; charset=utf-8")

    @app.exception_handler(NotFoundError)
    async def not_found_handler(_request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    return app


app = create_app()
