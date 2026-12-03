import asyncio

from fastapi import APIRouter, Request

from app.domain import invalid
from app.models.schemas import Health, InitData, Input, SaveTasks, Summary, Workspace

router = APIRouter(prefix="/api")


@router.get("/health", response_model=Health)
async def health(request: Request):
    state = request.app.state
    state.coordinator.check_health()
    result = await asyncio.to_thread(state.repo.health)
    state.coordinator.check_health()
    return result


@router.get("/data/summary", response_model=Summary)
async def summary(request: Request):
    return await asyncio.to_thread(request.app.state.repo.summary)


@router.post("/data/init", response_model=Summary)
async def init_data(body: InitData, request: Request):
    return await request.app.state.coordinator.init_data(body.model_dump())


@router.get("/tasks", response_model=Workspace)
async def tasks(request: Request):
    return await asyncio.to_thread(request.app.state.repo.workspace)


@router.put("/tasks", response_model=Workspace)
async def save_tasks(body: SaveTasks, request: Request):
    return await request.app.state.coordinator.save_tasks(body.model_dump()["tasks"], body.expected_config_version)


@router.post("/tasks/reset", response_model=Workspace)
async def reset_tasks(request: Request, body: Input | None = None):
    if body is None and await request.body():
        raise invalid("body", "请求体应为空或 JSON 对象")
    return await request.app.state.coordinator.reset_tasks()
