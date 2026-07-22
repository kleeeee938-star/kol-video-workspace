"""FastAPI application factory and static frontend entrypoint."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import update

from app.legacy_migration import migrate_legacy_assets, remove_legacy_formula_documents
from app.workspace_api import build_workspace_router
from app.workspace_db import Database, DistillationJob, backup_sqlite_database
from app.workspace_llm import WorkspaceLLM

STATIC_DIR = Path(__file__).parent / "static"


def create_app(
    database_url: str | None = None,
    llm_service=None,
    distiller_service=None,
    data_dir: str | Path | None = None,
    legacy_kb_root: str | Path | None = None,
) -> FastAPI:
    resolved_data = Path(data_dir or os.getenv("DATA_ROOT") or Path(__file__).parent / "data").resolve()
    resolved_data.mkdir(parents=True, exist_ok=True)
    url = database_url or os.getenv("DATABASE_URL") or f"sqlite:///{resolved_data / 'workspace.db'}"
    database = Database(url)
    build_sha = (os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("SOURCE_VERSION") or "dev").strip()[:40] or "dev"
    llm = llm_service or WorkspaceLLM()
    if distiller_service is None:
        from app.services.workspace_distiller import WorkspaceDistiller
        distiller_service = WorkspaceDistiller(llm, resolved_data)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if database_url is None:
            backup_sqlite_database(url, resolved_data)
            database.migrate_schema()
        else:
            database.create_schema()
        with database.sessions() as recovery_db:
            recovery_db.execute(
                update(DistillationJob)
                .where(DistillationJob.status.in_(["queued", "running"]))
                .values(
                    status="failed",
                    progress="服务重启后等待重试",
                    error="任务因服务重启中断，请人工重试",
                    result={"error_code": "service_interrupted"},
                )
            )
            recovery_db.commit()
        should_migrate = legacy_kb_root is not None or database_url is None
        if should_migrate and os.getenv("SKIP_LEGACY_MIGRATION") != "1":
            configured = Path(legacy_kb_root or os.getenv("KB_ROOT", "/app/knowledge-base"))
            fallback = Path(__file__).parent.parent / "knowledge-base"
            migrate_legacy_assets(database, configured if configured.exists() else fallback)
        remove_legacy_formula_documents(database)
        yield

    application = FastAPI(
        title="KOL 视频生产工作区",
        description="单工作区的产品、爆文、博主与合作项目管理",
        version="3.0.0",
        lifespan=lifespan,
        docs_url="/docs" if os.getenv("APP_ENV") != "production" else None,
        redoc_url=None,
    )
    application.state.database = database
    application.state.data_dir = resolved_data
    application.include_router(build_workspace_router(database, llm, resolved_data, distiller_service))

    @application.middleware("http")
    async def same_origin_writes(request: Request, call_next):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = request.headers.get("origin")
            request_host = request.headers.get("host", "").split(",", 1)[0].strip().lower().rstrip(".")
            configured_host = urlsplit(os.getenv("PUBLIC_URL", "")).netloc.lower().rstrip(".")
            origin_host = urlsplit(origin).netloc.lower().rstrip(".") if origin else ""
            allowed_hosts = {host for host in (request_host, configured_host) if host}
            if origin and (not origin_host or origin_host not in allowed_hosts):
                return JSONResponse(status_code=403, content={"detail": "已拦截跨站写入请求"})
        return await call_next(request)

    if STATIC_DIR.exists():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @application.get("/")
    async def root():
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8").replace("__STATIC_VERSION__", build_sha)
        return HTMLResponse(html, headers={"Cache-Control": "no-store, max-age=0, must-revalidate"})

    @application.get("/health")
    async def health():
        return {"status": "ok", "version": "3.0.0", "build": build_sha[:8], "storage": "configured"}

    return application


app = create_app()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
