import asyncio
import json
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BeforeValidator

from app.domain import DomainError, StateStoreFailure
from app.engine.dag_analyzer import build_plan
from app.models.schemas import DryRun, Execute, Plan, RunDetail, RunEnvelope, RunHistoryPage

router = APIRouter(prefix="/api/dag")


@router.post("/dry-run", response_model=Plan)
async def dry_run(body: DryRun, request: Request):
    workspace = await asyncio.to_thread(request.app.state.repo.workspace)
    is_draft = body.tasks is not None
    if is_draft:
        workspace["tasks"] = [task.model_dump() for task in body.tasks]
    return build_plan(workspace, body.max_workers, is_draft)


@router.post("/execute", status_code=202, response_model=RunDetail)
async def execute(body: Execute, request: Request):
    return await request.app.state.coordinator.execute(body.model_dump(exclude_unset=True))


def _integer_query(value: str | int) -> str | int:
    if isinstance(value, str) and not (value.isascii() and value.isdigit()):
        raise ValueError("每页条数须为 1 至 100 的整数")
    return value


@router.get("/runs", response_model=RunHistoryPage)
async def run_history(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100), BeforeValidator(_integer_query)] = 20,
    before: str | None = None,
):
    return await asyncio.to_thread(request.app.state.repo.list_runs, limit, before)


@router.get("/runs/latest", response_model=RunEnvelope)
async def latest(request: Request):
    return {"run": await asyncio.to_thread(request.app.state.repo.latest)}


async def read_run(state, run_id):
    detail = await asyncio.to_thread(state.repo.get_run, run_id)
    if detail is None:
        raise DomainError(404, "RUN_NOT_FOUND", "未找到该运行记录", {"run_id": run_id})
    return detail


@router.get("/runs/{run_id}", response_model=RunEnvelope)
async def run_detail(run_id: str, request: Request):
    return {"run": await read_run(request.app.state, run_id)}


def frame(name, sequence, payload):
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"id: {sequence}\nevent: {name}\ndata: {data}\n\n"


async def stream_events(state, run_id, queue, snapshot):
    cursor = snapshot["last_seq"]
    yield frame("snapshot", cursor, snapshot)
    while snapshot["status"] == "RUNNING":
        try:
            event = await asyncio.wait_for(queue.get(), timeout=15)
        except TimeoutError:
            yield ": heartbeat\n\n"
            continue
        if event is None:
            return
        name, payload = event
        seq = payload["seq"]
        if seq <= cursor:
            continue
        if seq != cursor + 1:
            # Re-read durable state rather than applying a delta to an incomplete view.
            try:
                snapshot = await read_run(state, run_id)
                state.coordinator.check_subscription(run_id)
            except (StateStoreFailure, DomainError):
                return
            cursor = snapshot["last_seq"]
            yield frame("snapshot", cursor, snapshot)
            continue
        yield frame(name, seq, payload)
        cursor = seq
        if name == "run_finished":
            return


class EventStream(StreamingResponse):
    media_type = "text/event-stream"

    def __init__(self, content, release):
        async def body():
            async for chunk in content:
                yield chunk
            # Unregister before Starlette sends the terminating HTTP chunk.
            release()

        super().__init__(body(), headers={
            "Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no",
        })
        self.release = release

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Also handles disconnects while sending headers or the very first frame.
            self.release()


@router.get("/runs/{run_id}/events", response_class=EventStream, status_code=200)
async def events(run_id: str, request: Request):
    state = request.app.state
    queue = state.broker.subscribe(run_id)

    def release():
        state.broker.unsubscribe(run_id, queue)

    try:
        state.coordinator.check_subscription(run_id)
        snapshot = await read_run(state, run_id)
        state.coordinator.check_subscription(run_id)
        return EventStream(stream_events(state, run_id, queue, snapshot), release)
    except BaseException:
        release()
        raise
