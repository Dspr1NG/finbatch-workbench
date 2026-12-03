import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import routes_dag, routes_data
from app.api.errors import register_handlers
from app.engine.events import EventBroker
from app.engine.executor import Coordinator
from app.storage.repository import Repository


def create_app(db_path: str | Path | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        path = db_path or os.environ.get("FINBATCH_DB_PATH") or (
            Path(__file__).resolve().parents[1] / "data" / "finbatch.db"
        )
        repo = Repository(path)
        broker = EventBroker()
        coordinator = Coordinator(repo, broker)
        await asyncio.to_thread(repo.open)
        app.state.repo = repo
        app.state.broker = broker
        app.state.coordinator = coordinator
        try:
            yield
        finally:
            try:
                await coordinator.shutdown()
            finally:
                await asyncio.to_thread(repo.close)

    error_json = {"application/json": {"schema": {
        "type": "object", "required": ["code", "message", "details"],
        "properties": {"code": {"type": "string"}, "message": {"type": "string"},
                       "details": {"type": "object"}},
    }}}
    app = FastAPI(title="FinBatch Workbench", lifespan=lifespan, responses={
        "4XX": {"description": "参数、运行 ID 或运行状态不满足请求条件", "content": error_json},
        503: {"description": "状态存储不可用", "content": error_json},
    })
    app.add_middleware(CORSMiddleware,
                       allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
                       allow_methods=["*"], allow_headers=["*"])
    register_handlers(app)
    app.include_router(routes_data.router)
    app.include_router(routes_dag.router)
    return app


app = create_app()
