"""Backend acceptance test harness.

Spawns real uvicorn processes against isolated temporary SQLite databases
(`FINBATCH_DB_PATH`) so every test exercises real HTTP, FastAPI lifespan,
SQLite persistence, SSE streaming, concurrency locking, and process restarts.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = PROJECT_ROOT / "backend"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class BackendServer:
    base_url: str
    db_path: Path
    port: int
    process: subprocess.Popen[str]

    def stop(self, force: bool = False) -> None:
        if self.process.poll() is not None:
            return
        if force:
            self.process.kill()
        else:
            self.process.terminate()
        try:
            self.process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)

    def read_logs(self) -> str:
        if self.process.stdout is None:
            return ""
        try:
            return self.process.stdout.read()
        except Exception:
            return ""


def start_backend_server(db_path: Path, startup_timeout: float = 15.0) -> BackendServer:
    if not BACKEND_DIR.exists():
        pytest.fail(f"后端目录不存在: {BACKEND_DIR}，请先按 docs/BACKEND_SPEC.md 实现后端。")

    port = _find_free_port()
    env = os.environ.copy()
    env["FINBATCH_DB_PATH"] = str(db_path)
    env["PYTHONUNBUFFERED"] = "1"

    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(BACKEND_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + startup_timeout
    last_error: str | None = None

    while time.monotonic() < deadline:
        if proc.poll() is not None:
            logs = proc.stdout.read() if proc.stdout else ""
            pytest.fail(
                f"后端进程提前退出 (code={proc.returncode})。\n命令: {' '.join(cmd)}\n日志:\n{logs}"
            )
        try:
            resp = httpx.get(f"{base_url}/api/health", timeout=1.0)
            if resp.status_code == 200:
                return BackendServer(
                    base_url=base_url,
                    db_path=db_path,
                    port=port,
                    process=proc,
                )
            last_error = f"HTTP {resp.status_code}: {resp.text}"
        except Exception as exc:
            last_error = str(exc)
        time.sleep(0.15)

    proc.kill()
    logs = proc.stdout.read() if proc.stdout else ""
    pytest.fail(
        f"后端在 {startup_timeout}s 内未就绪 ({base_url}/api/health)。\n最后错误: {last_error}\n日志:\n{logs}"
    )


@dataclass
class SSEMessage:
    event: str
    data: dict[str, Any]
    id: str | None = None


def iter_sse_messages(
    response: httpx.Response,
) -> Iterator[SSEMessage]:
    """Parse standard Server-Sent Events frames from a streaming httpx.Response."""
    event_name: str | None = None
    event_id: str | None = None
    data_lines: list[str] = []

    for raw_line in response.iter_lines():
        line = raw_line.rstrip("\r\n")
        if line == "":
            if data_lines:
                payload = "\n".join(data_lines)
                yield SSEMessage(
                    event=event_name or "message",
                    data=json.loads(payload),
                    id=event_id,
                )
            event_name = None
            event_id = None
            data_lines = []
            continue

        if line.startswith(":"):
            # Heartbeat or SSE comment
            continue
        if line.startswith("event:"):
            event_name = line[len("event:") :].strip()
        elif line.startswith("id:"):
            event_id = line[len("id:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].lstrip(" "))

    if data_lines:
        payload = "\n".join(data_lines)
        yield SSEMessage(
            event=event_name or "message",
            data=json.loads(payload),
            id=event_id,
        )


def collect_sse_until_finished(
    base_url: str, run_id: str, timeout: float = 20.0
) -> list[SSEMessage]:
    messages: list[SSEMessage] = []
    with httpx.Client(base_url=base_url, timeout=httpx.Timeout(timeout, read=timeout)) as client:
        with client.stream("GET", f"/api/dag/runs/{run_id}/events") as resp:
            assert resp.status_code == 200, f"SSE 连接失败: {resp.status_code} {resp.read()}"
            content_type = resp.headers.get("content-type", "")
            assert "text/event-stream" in content_type, f"SSE Content-Type 异常: {content_type}"
            for msg in iter_sse_messages(resp):
                messages.append(msg)
                if msg.event == "run_finished":
                    break
                if msg.event == "snapshot" and msg.data.get("status") in ("SUCCESS", "FAILED"):
                    break
    return messages


def wait_run_terminal(base_url: str, run_id: str, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    with httpx.Client(base_url=base_url, timeout=5.0) as client:
        while time.monotonic() < deadline:
            resp = client.get(f"/api/dag/runs/{run_id}")
            assert resp.status_code == 200, resp.text
            run = resp.json()["run"]
            if run["status"] in ("SUCCESS", "FAILED"):
                return run
            time.sleep(0.08)
    pytest.fail(f"运行 {run_id} 在 {timeout}s 内未到达终态")


@pytest.fixture()
def server(tmp_path: Path) -> Iterator[BackendServer]:
    """Fresh backend server + isolated SQLite DB per test."""
    db_path = tmp_path / "finbatch_test.db"
    srv = start_backend_server(db_path)
    try:
        yield srv
    finally:
        srv.stop()


@pytest.fixture()
def client(server: BackendServer) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=server.base_url, timeout=10.0) as http_client:
        yield http_client
