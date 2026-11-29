"""End-to-end verification tests for StatGuard against Local Flagsmith Sandbox (plus read-only Cloud check)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from tests.conftest import (
    AGENT_DIR,
    APP_DIR,
    REPO_ROOT,
    SANDBOX_ADMIN_TOKEN,
    SANDBOX_CLIENT_KEY,
    SETUP_DIR,
    TRAFFIC_DIR,
    python_for_project,
    sandbox_env,
    start_sandbox_server,
    statguard_cmd_prefix,
    stop_process,
)
from tests.redactor import _parse_env_file, redact_text


def _run_provision(env: dict[str, str], extra_args: list[str] | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [
        *python_for_project(REPO_ROOT / "sandbox"),
        str(SETUP_DIR / "provision_flagsmith.py"),
        "--mode",
        "sandbox",
        "--env-file",
        "/dev/null",
        "--no-update-env",
        *(extra_args or []),
    ]
    return subprocess.run(cmd, cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=False)


def _run_traffic(
    mode: str,
    env: dict[str, str],
    base_url: str,
    *,
    count: int | None = None,
    seed: int = 42,
    verify_stickiness: bool = True,
) -> dict[str, object]:
    cmd = [
        "node",
        str(TRAFFIC_DIR / "simulate.mjs"),
        "--mode",
        mode,
        "--seed",
        str(seed),
        "--api-url",
        f"{base_url}/api/v1/",
        "--events-url",
        f"{base_url}/api/",
        "--env-key",
        SANDBOX_CLIENT_KEY,
        "--json",
    ]
    if count is not None:
        cmd.extend(["--count", str(count)])
    if verify_stickiness:
        cmd.append("--verify-stickiness")
    res = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"simulate.mjs --mode {mode} failed: {res.stdout}\n{res.stderr}"
    return json.loads(res.stdout)


def _run_statguard(args: list[str], env: dict[str, str], stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [*statguard_cmd_prefix(), *args]
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )


def _reset_and_provision(base_url: str, env: dict[str, str]) -> int:
    reset = httpx.post(f"{base_url}/_sandbox/reset", json={"preseed": False}, timeout=5)
    assert reset.status_code == 200
    prov = _run_provision(env)
    assert prov.returncode == 0, f"provision_flagsmith.py failed: {prov.stdout}\n{prov.stderr}"
    # Idempotency check: second invocation also succeeds
    prov2 = _run_provision(env)
    assert prov2.returncode == 0, f"idempotent provision failed: {prov2.stdout}\n{prov2.stderr}"

    exps = httpx.get(
        f"{base_url}/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/",
        headers={"Authorization": f"Api-Key {SANDBOX_ADMIN_TOKEN}"},
        timeout=5,
    )
    assert exps.status_code == 200
    payload = exps.json()
    results = payload.get("results", payload) if isinstance(payload, dict) else payload
    assert len(results) >= 1
    exp = results[0]
    assert exp["status"] == "running"
    return int(exp["id"])


def _prepare_isolated_repo_copy(tmp_path: Path) -> Path:
    """Create an isolated git repo copy of StatGuard for destructive Janitor tests."""
    repo_copy = tmp_path / "statguard-copy"

    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        for name in names:
            if name in {".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", "dist", "proof"}:
                ignored.add(name)
            elif name.startswith(".env") and name != ".env.example":
                ignored.add(name)
        return ignored

    shutil.copytree(REPO_ROOT, repo_copy, ignore=_ignore)
    if (APP_DIR / "node_modules").exists():
        os.symlink(APP_DIR / "node_modules", repo_copy / "app" / "node_modules")

    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_copy), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "StatGuard Test"], cwd=str(repo_copy), check=True)
    subprocess.run(["git", "config", "user.email", "statguard@example.invalid"], cwd=str(repo_copy), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo_copy), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "chore: baseline for janitor test"], cwd=str(repo_copy), check=True, capture_output=True)
    return repo_copy


def test_e2e_statguard_gates_and_janitor(tmp_path: Path) -> None:
    proc, _port, base_url = start_sandbox_server(preseed=False, no_rate_limit=True)
    try:
        env = sandbox_env(_port)

        # Gate 2: Smoke / collecting data (<50 identities per arm)
        exp_id = _reset_and_provision(base_url, env)
        _run_traffic("smoke", env, base_url, count=20, seed=11)
        eval_smoke = _run_statguard(["evaluate", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY, "--json"], env)
        assert eval_smoke.returncode == 2, f"Expected exit 2, got {eval_smoke.returncode}: {eval_smoke.stdout}\n{eval_smoke.stderr}"
        smoke_data = json.loads(eval_smoke.stdout)
        assert smoke_data["verdict"] == "BLOCKED_COLLECTING_DATA"

        # Gate 1 / A/A Baseline: balanced exposures, SRM >= 0.001, CI crosses zero
        exp_id = _reset_and_provision(base_url, env)
        aa_sim = _run_traffic("aa", env, base_url, count=600, seed=101)
        assert aa_sim["stickiness_verified"] is True
        eval_aa = _run_statguard(["evaluate", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY, "--json"], env)
        assert eval_aa.returncode == 2
        aa_data = json.loads(eval_aa.stdout)
        assert aa_data["srm_p_value"] is not None and aa_data["srm_p_value"] >= 0.001
        assert aa_data["verdict"] == "BLOCKED_INCONCLUSIVE"

        # Gate 3: Bayesian Mirage (502 sessions, 79.7% win prob, 95% CI crosses 0)
        exp_id = _reset_and_provision(base_url, env)
        _run_traffic("mirage", env, base_url, count=502, seed=42)
        eval_mirage = _run_statguard(["evaluate", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY, "--json"], env)
        assert eval_mirage.returncode == 2
        mirage_data = json.loads(eval_mirage.stdout)
        assert mirage_data["verdict"] == "BLOCKED_INCONCLUSIVE"
        primary_mirage = mirage_data["goal_metrics"][0]
        assert primary_mirage["ci_low"] < 0 < primary_mirage["ci_high"]
        assert 0.70 <= primary_mirage["chance_to_win"] <= 0.94
        assert primary_mirage["additional_sessions_needed_per_arm"] > 0

        ship_mirage = _run_statguard(
            ["ship", "--experiment-id", str(exp_id), "--repo-root", str(tmp_path), "--env-key", SANDBOX_CLIENT_KEY, "--skip-pr"],
            env,
            stdin_text="APPROVE\n",
        )
        assert ship_mirage.returncode == 2

        # Gate 4: Guardrail regression despite primary lift clearing zero
        exp_id = _reset_and_provision(base_url, env)
        _run_traffic("guardrail", env, base_url, count=800, seed=42)
        eval_guard = _run_statguard(["evaluate", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY, "--json"], env)
        assert eval_guard.returncode == 2
        guard_data = json.loads(eval_guard.stdout)
        assert guard_data["verdict"] == "BLOCKED_GUARDRAIL"
        assert guard_data["goal_metrics"][0]["ci_low"] > 0
        assert guard_data["goal_metrics"][0]["chance_to_win"] >= 0.95

        ship_guard = _run_statguard(
            ["ship", "--experiment-id", str(exp_id), "--repo-root", str(tmp_path), "--env-key", SANDBOX_CLIENT_KEY, "--skip-pr"],
            env,
            stdin_text="APPROVE\n",
        )
        assert ship_guard.returncode == 2

        # Gate 5 & 6: Converged ship -> reject on non-APPROVE -> succeed on APPROVE
        exp_id = _reset_and_provision(base_url, env)
        _run_traffic("converged", env, base_url, count=800, seed=42)
        eval_conv = _run_statguard(["evaluate", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY, "--json"], env)
        assert eval_conv.returncode == 0, f"Expected SHIP_READY (0): {eval_conv.stdout}\n{eval_conv.stderr}"
        conv_data = json.loads(eval_conv.stdout)
        assert conv_data["verdict"] == "SHIP_READY"
        assert conv_data["winning_variant"] == "preloaded_starter"
        assert conv_data["srm_p_value"] >= 0.001

        repo_copy = _prepare_isolated_repo_copy(tmp_path)

        # Rejection check
        ship_reject = _run_statguard(
            ["ship", "--experiment-id", str(exp_id), "--repo-root", str(repo_copy), "--env-key", SANDBOX_CLIENT_KEY, "--skip-pr"],
            env,
            stdin_text="NOPE\n",
        )
        assert ship_reject.returncode == 3

        # Approval check
        ship_approve = _run_statguard(
            ["ship", "--experiment-id", str(exp_id), "--repo-root", str(repo_copy), "--env-key", SANDBOX_CLIENT_KEY, "--skip-pr"],
            env,
            stdin_text="APPROVE\n",
        )
        assert ship_approve.returncode == 0, f"ship APPROVE failed: {ship_approve.stdout}\n{ship_approve.stderr}"

        # Confirm Flagsmith experiment completed & feature archived
        headers_admin = {"Authorization": f"Api-Key {SANDBOX_ADMIN_TOKEN}"}
        exp_after = httpx.get(
            f"{base_url}/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/{exp_id}/",
            headers=headers_admin,
            timeout=5,
        ).json()
        assert exp_after["status"] == "completed"

        features_after = httpx.get(
            f"{base_url}/api/v1/projects/1/features/",
            headers=headers_admin,
            timeout=5,
        ).json()
        feats = features_after.get("results", features_after) if isinstance(features_after, dict) else features_after
        flag = next(f for f in feats if f["name"] == "workspace_onboarding_mode")
        assert flag["is_archived"] is True

        # Confirm zero occurrences of workspace_onboarding_mode remain in repo_copy/app/
        rg_res = subprocess.run(
            ["rg", "workspace_onboarding_mode", "app/"],
            cwd=str(repo_copy),
            capture_output=True,
            text=True,
            check=False,
        )
        assert rg_res.returncode == 1, f"Remaining dead flag references:\n{rg_res.stdout}"

        # Confirm cleaned app builds and passes tests
        build_res = subprocess.run(
            ["npm", "run", "build"],
            cwd=str(repo_copy / "app"),
            capture_output=True,
            text=True,
            check=False,
        )
        assert build_res.returncode == 0, f"Cleaned app build failed: {build_res.stdout}\n{build_res.stderr}"

        test_res = subprocess.run(
            ["npm", "test"],
            cwd=str(repo_copy / "app"),
            capture_output=True,
            text=True,
            check=False,
        )
        assert test_res.returncode == 0, f"Cleaned app tests failed: {test_res.stdout}\n{test_res.stderr}"
    finally:
        stop_process(proc)


def test_live_cloud_readonly_health_if_configured() -> None:
    """Non-destructive read-only health check against Flagsmith Cloud when .env holds Cloud keys."""
    env_vars = _parse_env_file(REPO_ROOT / ".env")
    env_key = env_vars.get("FLAGSMITH_ENVIRONMENT_KEY") or env_vars.get("FLAGSMITH_CLIENT_KEY")
    api_key = env_vars.get("FLAGSMITH_API_KEY")
    if not env_key or not api_key or env_key.startswith(("your_", "fs_sandbox_")) or api_key.startswith(("your_", "fs_sandbox_")):
        pytest.skip("Live Flagsmith Cloud credentials not configured in .env")

    # Read-only SDK flags + Admin environment + warehouse check
    sdk_resp = httpx.get(
        "https://edge.api.flagsmith.com/api/v1/flags/",
        headers={"X-Environment-Key": env_key},
        timeout=15,
    )
    assert sdk_resp.status_code == 200, f"Cloud SDK flags check failed: {sdk_resp.status_code}"

    admin_headers = {"Authorization": f"Api-Key {api_key}"}
    env_resp = httpx.get(
        f"https://api.flagsmith.com/api/v1/environments/{env_key}/",
        headers=admin_headers,
        timeout=15,
    )
    assert env_resp.status_code == 200, redact_text(f"Cloud env check failed: {env_resp.status_code} {env_resp.text}", REPO_ROOT)

    wh_resp = httpx.get(
        f"https://api.flagsmith.com/api/v1/environments/{env_key}/warehouse-connections/",
        headers=admin_headers,
        timeout=15,
    )
    assert wh_resp.status_code == 200
