"""Shared fixtures and subprocess helpers for StatGuard test and proof suites."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
SANDBOX_DIR = REPO_ROOT / "sandbox"
AGENT_DIR = REPO_ROOT / "agent"
APP_DIR = REPO_ROOT / "app"
TRAFFIC_DIR = REPO_ROOT / "scripts" / "traffic"
SETUP_DIR = REPO_ROOT / "scripts" / "setup"
SKILL_DIR = REPO_ROOT / ".claude" / "skills" / "flagsmith-statguard-ship"
PROOF_DIR = REPO_ROOT / "proof"

SANDBOX_CLIENT_KEY = "fs_sandbox_client_key"
SANDBOX_ADMIN_TOKEN = "fs_sandbox_admin_token"


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def python_for_project(project_dir: Path) -> list[str]:
    """Return command prefix to run Python inside a component's isolated env."""
    venv_python = project_dir / ".venv" / "bin" / "python"
    if venv_python.is_file():
        return [str(venv_python)]
    # Pure-stdlib components like sandbox/ can run directly under the active test Python
    if project_dir == SANDBOX_DIR:
        return [sys.executable]
    return ["uv", "run", "--project", str(project_dir), "python"]


def statguard_cmd_prefix() -> list[str]:
    """Return command prefix to run the StatGuard CLI."""
    venv_bin = AGENT_DIR / ".venv" / "bin" / "statguard"
    if venv_bin.is_file():
        return [str(venv_bin)]
    venv_python = AGENT_DIR / ".venv" / "bin" / "python"
    if venv_python.is_file():
        return [str(venv_python), "-m", "statguard_agent"]
    return ["uv", "run", "--project", str(AGENT_DIR), "python", "-m", "statguard_agent"]


def sandbox_env(port: int) -> dict[str, str]:
    """Build clean isolated environment variables pointing at a sandbox port."""
    env = os.environ.copy()
    host_key = f"FLAGSMITH_API_KEY_127_0_0_1_{port}"
    access_key = f"FLAGSMITH_ACCESS_TOKEN_127_0_0_1_{port}"
    env_key_host = f"FLAGSMITH_ENVIRONMENT_KEY_127_0_0_1_{port}"
    env.update(
        {
            "STATGUARD_MODE": "sandbox",
            "FLAGSMITH_CLIENT_KEY": SANDBOX_CLIENT_KEY,
            "FLAGSMITH_ENVIRONMENT_KEY": SANDBOX_CLIENT_KEY,
            "FLAGSMITH_API_KEY": SANDBOX_ADMIN_TOKEN,
            host_key: SANDBOX_ADMIN_TOKEN,
            access_key: SANDBOX_ADMIN_TOKEN,
            env_key_host: SANDBOX_CLIENT_KEY,
            "FLAGSMITH_API_URL": f"http://127.0.0.1:{port}/api/v1/",
            "FLAGSMITH_EVENTS_URL": f"http://127.0.0.1:{port}/api/",
            "FLAGSMITH_ADMIN_API_URL": f"http://127.0.0.1:{port}",
            "VITE_FLAGSMITH_ENV_KEY": SANDBOX_CLIENT_KEY,
            "VITE_FLAGSMITH_API_URL": f"http://127.0.0.1:{port}/api/v1/",
            "VITE_FLAGSMITH_EVENTS_URL": f"http://127.0.0.1:{port}/api/",
            "SANDBOX_HOST": "127.0.0.1",
            "SANDBOX_PORT": str(port),
        }
    )
    return env


def start_sandbox_server(
    port: int | None = None,
    *,
    preseed: bool = False,
    no_rate_limit: bool = True,
) -> tuple[subprocess.Popen[str], int, str]:
    """Launch sandbox.server on a free local port and wait until /health returns 200."""
    chosen_port = port or find_free_port()
    cmd = [
        *python_for_project(SANDBOX_DIR),
        "-m",
        "sandbox.server",
        "--host",
        "127.0.0.1",
        "--port",
        str(chosen_port),
    ]
    if preseed:
        cmd.append("--preseed-experiment")
    if no_rate_limit:
        cmd.append("--no-rate-limit")

    env = sandbox_env(chosen_port)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)

    proc = subprocess.Popen(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    base_url = f"http://127.0.0.1:{chosen_port}"
    deadline = time.monotonic() + 20.0
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            raise RuntimeError(
                f"sandbox.server exited early ({proc.returncode}): stdout={out}\nstderr={err}"
            )
        try:
            resp = httpx.get(f"{base_url}/health", timeout=1.0)
            if resp.status_code == 200:
                return proc, chosen_port, base_url
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(0.15)

    proc.terminate()
    raise RuntimeError(f"sandbox.server failed healthcheck on {base_url}: {last_err}")


def stop_process(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


@pytest.fixture(scope="session")
def ensure_sandbox_importable() -> None:
    repo_str = str(REPO_ROOT)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)


@pytest.fixture()
def running_sandbox() -> Iterator[tuple[int, str, dict[str, str]]]:
    proc, port, base_url = start_sandbox_server(preseed=False, no_rate_limit=True)
    try:
        yield port, base_url, sandbox_env(port)
    finally:
        stop_process(proc)
