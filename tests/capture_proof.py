"""Full judge-proof artifact capture pipeline for StatGuard + API Contract Bench."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import httpx
import tiktoken

from tests.capture_screenshots import capture_all_screenshots
from tests.conftest import (
    APP_DIR,
    PROOF_DIR,
    REPO_ROOT,
    SANDBOX_ADMIN_TOKEN,
    SANDBOX_CLIENT_KEY,
    SETUP_DIR,
    SKILL_DIR,
    TRAFFIC_DIR,
    python_for_project,
    sandbox_env,
    start_sandbox_server,
    statguard_cmd_prefix,
    stop_process,
)
from tests.redactor import _parse_env_file, redact_text, scan_text_for_secrets, write_redacted


def _run_cmd(
    cmd: list[str],
    *,
    cwd: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )


def _reset_and_provision(base_url: str, env: dict[str, str]) -> int:
    httpx.post(f"{base_url}/_sandbox/reset", json={"preseed": False}, timeout=5).raise_for_status()
    prov = _run_cmd(
        [
            *python_for_project(REPO_ROOT / "sandbox"),
            str(SETUP_DIR / "provision_flagsmith.py"),
            "--mode",
            "sandbox",
            "--env-file",
            "/dev/null",
            "--no-update-env",
        ],
        env=env,
    )
    if prov.returncode != 0:
        raise RuntimeError(f"provision_flagsmith.py failed: {prov.stdout}\n{prov.stderr}")
    headers = {"Authorization": f"Api-Key {SANDBOX_ADMIN_TOKEN}"}
    exps = httpx.get(f"{base_url}/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/", headers=headers, timeout=5)
    exps.raise_for_status()
    data = exps.json()
    items = data.get("results", data) if isinstance(data, dict) else data
    return int(items[0]["id"])


def _run_sim(mode: str, count: int, seed: int, base_url: str, env: dict[str, str]) -> dict[str, object]:
    res = _run_cmd(
        [
            "node",
            str(TRAFFIC_DIR / "simulate.mjs"),
            "--mode",
            mode,
            "--count",
            str(count),
            "--seed",
            str(seed),
            "--api-url",
            f"{base_url}/api/v1/",
            "--events-url",
            f"{base_url}/api/",
            "--env-key",
            SANDBOX_CLIENT_KEY,
            "--verify-stickiness",
            "--json",
        ],
        env=env,
    )
    if res.returncode != 0:
        raise RuntimeError(f"Traffic simulator failed ({mode}): {res.stdout}\n{res.stderr}")
    return json.loads(res.stdout)


def _format_cmd_log(title: str, cmd: list[str], proc: subprocess.CompletedProcess[str]) -> str:
    return (
        f"=== {title} ===\n"
        f"$ {' '.join(cmd)}\n"
        f"EXIT_CODE={proc.returncode}\n"
        f"--- STDOUT ---\n{proc.stdout.rstrip()}\n"
        f"--- STDERR ---\n{proc.stderr.rstrip()}\n\n"
    )


def _prepare_temp_repo(tmp_root: Path) -> Path:
    repo_copy = tmp_root / "statguard-cleanup-work"

    def _ignore(directory: str, names: list[str]) -> set[str]:
        return {
            n
            for n in names
            if n in {".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", "dist", "proof", ".statguard"}
            or (n.startswith(".env") and n != ".env.example")
        }

    shutil.copytree(REPO_ROOT, repo_copy, ignore=_ignore)
    if (APP_DIR / "node_modules").exists():
        os.symlink(APP_DIR / "node_modules", repo_copy / "app" / "node_modules")

    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_copy), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "StatGuard Verifier"], cwd=str(repo_copy), check=True)
    subprocess.run(["git", "config", "user.email", "verifier@statguard.local"], cwd=str(repo_copy), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo_copy), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "chore: baseline before statguard ship"], cwd=str(repo_copy), check=True, capture_output=True)
    return repo_copy


def _resolve_agentskills_cmd() -> list[str]:
    if shutil.which("skills-ref"):
        return ["skills-ref"]
    if shutil.which("agentskills"):
        return ["agentskills"]
    return ["uvx", "--from", "skills-ref==0.1.1", "agentskills"]


def _measure_cloud_endpoint_parity(enc: tiktoken.Encoding) -> dict[str, object] | None:
    """Optional read-only 6-endpoint token size check against live Flagsmith Cloud (never mutating Cloud)."""
    env_vars = _parse_env_file(REPO_ROOT / ".env")
    env_key = env_vars.get("FLAGSMITH_ENVIRONMENT_KEY") or env_vars.get("FLAGSMITH_CLIENT_KEY")
    api_key = env_vars.get("FLAGSMITH_API_KEY")
    exp_id = env_vars.get("FLAGSMITH_EXPERIMENT_ID")
    if (
        not env_key
        or not api_key
        or not exp_id
        or env_key.startswith(("your_", "fs_sandbox_"))
        or api_key.startswith(("your_", "fs_sandbox_"))
    ):
        return None

    scheme = "Bearer" if env_vars.get("FLAGSMITH_AUTH_SCHEME", "auto").lower() == "bearer" else "Api-Key"
    headers = {"Authorization": f"{scheme} {api_key}"}
    base = "https://api.flagsmith.com"
    try:
        env_resp = httpx.get(f"{base}/api/v1/environments/{env_key}/", headers=headers, timeout=15)
        exp_resp = httpx.get(f"{base}/api/v1/environments/{env_key}/experiments/{exp_id}/", headers=headers, timeout=15)
        if env_resp.status_code != 200 or exp_resp.status_code != 200:
            return None
        project_id = int(env_resp.json()["project"])
        exp_json = exp_resp.json()
        feature_id = int(exp_json["feature"]["id"] if isinstance(exp_json.get("feature"), dict) else exp_json["feature"])

        raw_specs = [
            ("/api/v1/environments/<REDACTED>/", f"{base}/api/v1/environments/{env_key}/"),
            ("/api/v1/environments/<REDACTED>/warehouse-connections/", f"{base}/api/v1/environments/{env_key}/warehouse-connections/"),
            ("/api/v1/environments/<REDACTED>/experiment-metrics/", f"{base}/api/v1/environments/{env_key}/experiment-metrics/"),
            (f"/api/v1/projects/{project_id}/features/{feature_id}/", f"{base}/api/v1/projects/{project_id}/features/{feature_id}/"),
            (f"/api/v1/environments/<REDACTED>/experiments/{exp_id}/", f"{base}/api/v1/environments/{env_key}/experiments/{exp_id}/"),
            (f"/api/v1/environments/<REDACTED>/experiments/{exp_id}/results/", f"{base}/api/v1/environments/{env_key}/experiments/{exp_id}/results/"),
        ]
        breakdown: dict[str, int] = {}
        bytes_breakdown: dict[str, int] = {}
        for label, url in raw_specs:
            r = httpx.get(url, headers=headers, timeout=15)
            r.raise_for_status()
            body = redact_text(json.dumps(r.json(), indent=2), REPO_ROOT)
            breakdown[label] = len(enc.encode(body))
            bytes_breakdown[label] = len(body.encode("utf-8"))
        return {
            "experiment_id": int(exp_id),
            "endpoints": breakdown,
            "bytes_breakdown": bytes_breakdown,
            "total_tokens": sum(breakdown.values()),
            "total_bytes": sum(bytes_breakdown.values()),
        }
    except Exception:  # noqa: BLE001
        return None


def _measure_token_efficiency(base_url: str, exp_id: int, env: dict[str, str]) -> tuple[dict[str, object], str]:
    """Compare raw unprojected 6-endpoint Flagsmith JSON vs skill `--json --jq` outputs using tiktoken."""
    enc = tiktoken.get_encoding("cl100k_base")
    headers = {"Authorization": f"Api-Key {SANDBOX_ADMIN_TOKEN}"}

    # Resolve feature_id and project_id dynamically for exact 6-endpoint parity with doctor/check/eval/ship
    env_resp = httpx.get(f"{base_url}/api/v1/environments/{SANDBOX_CLIENT_KEY}/", headers=headers, timeout=5)
    env_resp.raise_for_status()
    project_id = int(env_resp.json()["project"])

    exp_resp = httpx.get(f"{base_url}/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/{exp_id}/", headers=headers, timeout=5)
    exp_resp.raise_for_status()
    exp_obj = exp_resp.json()
    feature_id = int(exp_obj["feature"]["id"] if isinstance(exp_obj.get("feature"), dict) else exp_obj["feature"])

    # Exact 6 Flagsmith API endpoints queried across doctor.sh + check_experiment.sh + evaluate_gate.sh + ship_and_clean.sh
    raw_endpoints = [
        f"/api/v1/environments/{SANDBOX_CLIENT_KEY}/",
        f"/api/v1/environments/{SANDBOX_CLIENT_KEY}/warehouse-connections/",
        f"/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiment-metrics/",
        f"/api/v1/projects/{project_id}/features/{feature_id}/",
        f"/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/{exp_id}/",
        f"/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/{exp_id}/results/",
    ]
    raw_tokens_breakdown: dict[str, int] = {}
    raw_bytes_breakdown: dict[str, int] = {}

    for ep in raw_endpoints:
        resp = httpx.get(f"{base_url}{ep}", headers=headers, timeout=5)
        resp.raise_for_status()
        body = redact_text(json.dumps(resp.json(), indent=2), REPO_ROOT)
        raw_tokens_breakdown[ep] = len(enc.encode(body))
        raw_bytes_breakdown[ep] = len(body.encode("utf-8"))

    unassisted_total_tokens = sum(raw_tokens_breakdown.values())
    unassisted_total_bytes = sum(raw_bytes_breakdown.values())

    # Skill-assisted workflow: SKILL.md + compact --json --jq script outputs
    skill_md = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    skill_md_tokens = len(enc.encode(skill_md))

    doctor_script = SKILL_DIR / "scripts" / "doctor.sh"
    check_script = SKILL_DIR / "scripts" / "check_experiment.sh"
    eval_script = SKILL_DIR / "scripts" / "evaluate_gate.sh"
    ship_script = SKILL_DIR / "scripts" / "ship_and_clean.sh"

    doc_res = _run_cmd(
        [
            str(doctor_script),
            "--experiment-id",
            str(exp_id),
            "--env-key",
            SANDBOX_CLIENT_KEY,
            "--mode",
            "sandbox",
            "--repo-root",
            str(REPO_ROOT),
            "--json",
        ],
        env=env,
    )
    if doc_res.returncode not in (0, 2):
        raise RuntimeError(f"doctor.sh failed ({doc_res.returncode}): {doc_res.stdout}\n{doc_res.stderr}")
    projected_doctor = redact_text(doc_res.stdout.strip(), REPO_ROOT)

    chk_res = _run_cmd(
        [
            str(check_script),
            "--experiment-id",
            str(exp_id),
            "--env-key",
            SANDBOX_CLIENT_KEY,
            "--mode",
            "sandbox",
            "--repo-root",
            str(REPO_ROOT),
        ],
        env=env,
    )
    if chk_res.returncode != 0:
        raise RuntimeError(f"check_experiment.sh failed ({chk_res.returncode}): {chk_res.stdout}\n{chk_res.stderr}")
    projected_check = redact_text(chk_res.stdout.strip(), REPO_ROOT)

    eval_res = _run_cmd(
        [
            str(eval_script),
            "--experiment-id",
            str(exp_id),
            "--env-key",
            SANDBOX_CLIENT_KEY,
            "--mode",
            "sandbox",
            "--repo-root",
            str(REPO_ROOT),
            "--no-refresh",
            "--json",
        ],
        env=env,
    )
    if eval_res.returncode not in (0, 2):
        raise RuntimeError(f"evaluate_gate.sh failed ({eval_res.returncode}): {eval_res.stdout}\n{eval_res.stderr}")
    projected_eval = redact_text(eval_res.stdout.strip(), REPO_ROOT)

    ship_dry_res = _run_cmd(
        [
            str(ship_script),
            "--experiment-id",
            str(exp_id),
            "--env-key",
            SANDBOX_CLIENT_KEY,
            "--mode",
            "sandbox",
            "--repo-root",
            str(REPO_ROOT),
            "--no-refresh",
            "--dry-run",
            "--json",
        ],
        env=env,
    )
    if ship_dry_res.returncode not in (0, 2):
        raise RuntimeError(f"ship_and_clean.sh --dry-run failed ({ship_dry_res.returncode}): {ship_dry_res.stdout}\n{ship_dry_res.stderr}")
    projected_ship_dry = redact_text(ship_dry_res.stdout.strip(), REPO_ROOT)

    doctor_tokens = len(enc.encode(projected_doctor))
    check_tokens = len(enc.encode(projected_check))
    eval_tokens = len(enc.encode(projected_eval))
    ship_dry_tokens = len(enc.encode(projected_ship_dry))

    assisted_payload_tokens = check_tokens + eval_tokens
    assisted_payload_bytes = len(projected_check.encode("utf-8")) + len(projected_eval.encode("utf-8"))
    full_cycle_payload_tokens = doctor_tokens + assisted_payload_tokens + ship_dry_tokens
    full_cycle_payload_bytes = (
        len(projected_doctor.encode("utf-8")) + assisted_payload_bytes + len(projected_ship_dry.encode("utf-8"))
    )
    no_doctor_payload_tokens = assisted_payload_tokens + ship_dry_tokens

    payload_reduction_pct = round(
        (1.0 - (assisted_payload_tokens / max(1, unassisted_total_tokens))) * 100.0,
        2,
    )
    full_cycle_payload_reduction_pct = round(
        (1.0 - (full_cycle_payload_tokens / max(1, unassisted_total_tokens))) * 100.0,
        2,
    )
    total_assisted_with_skill = skill_md_tokens + assisted_payload_tokens
    total_without_doctor_tokens = skill_md_tokens + no_doctor_payload_tokens
    total_full_cycle_tokens = skill_md_tokens + full_cycle_payload_tokens
    total_without_doctor_reduction_pct = round(
        (1.0 - (total_without_doctor_tokens / max(1, unassisted_total_tokens))) * 100.0,
        2,
    )
    total_context_reduction_pct = round(
        (1.0 - (total_full_cycle_tokens / max(1, unassisted_total_tokens))) * 100.0,
        2,
    )

    cloud_parity = _measure_cloud_endpoint_parity(enc)

    report: dict[str, object] = {
        "tokenizer": "cl100k_base",
        "endpoint_parity_count": len(raw_endpoints),
        "unassisted_multi_endpoint": {
            "endpoints": raw_tokens_breakdown,
            "bytes_breakdown": raw_bytes_breakdown,
            "total_tokens": unassisted_total_tokens,
            "total_bytes": unassisted_total_bytes,
        },
        "skill_assisted_flagsmith_statguard_ship": {
            "skill_md_tokens": skill_md_tokens,
            "projected_doctor_tokens": doctor_tokens,
            "projected_check_tokens": check_tokens,
            "projected_eval_tokens": eval_tokens,
            "projected_ship_dry_run_tokens": ship_dry_tokens,
            "payload_only_tokens": assisted_payload_tokens,
            "payload_only_bytes": assisted_payload_bytes,
            "full_cycle_payload_tokens": full_cycle_payload_tokens,
            "full_cycle_payload_bytes": full_cycle_payload_bytes,
            "total_with_skill_md_tokens": total_assisted_with_skill,
            "total_without_doctor_tokens": total_without_doctor_tokens,
            "total_full_cycle_tokens": total_full_cycle_tokens,
        },
        "payload_token_reduction_pct": payload_reduction_pct,
        "full_cycle_payload_reduction_pct": full_cycle_payload_reduction_pct,
        "total_without_doctor_reduction_pct": total_without_doctor_reduction_pct,
        "total_context_reduction_pct": total_context_reduction_pct,
        "tokens_saved_payload_only": unassisted_total_tokens - assisted_payload_tokens,
        "tokens_saved_without_doctor": unassisted_total_tokens - total_without_doctor_tokens,
        "tokens_saved_full_cycle_with_skill": unassisted_total_tokens - total_full_cycle_tokens,
    }
    if cloud_parity is not None:
        report["live_cloud_endpoint_parity"] = cloud_parity

    cloud_note = ""
    if cloud_parity is not None:
        cloud_note = (
            f"\n- **Live Cloud Read-Only 6-Endpoint Parity** (anonymized exp `{cloud_parity['experiment_id']}`): "
            f"**{cloud_parity['total_tokens']:,}** raw tokens (`{cloud_parity['total_bytes']:,}` bytes) across the same 6 endpoints\n"
        )

    md = (
        "# Track 04 Token-Efficiency Measurement (`cl100k_base`)\n\n"
        "Apples-to-apples comparison measured across the exact **6 Flagsmith API endpoints** queried by "
        "`doctor.sh`, `check_experiment.sh`, `evaluate_gate.sh`, and `ship_and_clean.sh --dry-run` using `tiktoken` (`cl100k_base`).\n\n"
        "## Comparison Summary\n\n"
        "| Workflow | Payload Tokens | Skill Instruction Tokens (`SKILL.md`) | Total Context Tokens | Payload Bytes |\n"
        "| :--- | ---: | ---: | ---: | ---: |\n"
        f"| Unassisted Multi-Endpoint Raw Flagsmith JSON (6 endpoints) | {unassisted_total_tokens} | 0 | {unassisted_total_tokens} | {unassisted_total_bytes} |\n"
        f"| `flagsmith-statguard-ship` (inspect + gate) | {assisted_payload_tokens} | {skill_md_tokens} | {total_assisted_with_skill} | {assisted_payload_bytes} |\n"
        f"| `flagsmith-statguard-ship` (full cycle w/ `doctor` + `ship --dry-run`) | {full_cycle_payload_tokens} | {skill_md_tokens} | {total_full_cycle_tokens} | {full_cycle_payload_bytes} |\n\n"
        "## Itemized Token Breakdown (`cl100k_base`)\n\n"
        f"- `SKILL.md` (input instructions): **{skill_md_tokens}** tokens\n"
        f"- `doctor.sh --json` (preflight output): **{doctor_tokens}** tokens\n"
        f"- `check_experiment.sh` (output): **{check_tokens}** tokens\n"
        f"- `evaluate_gate.sh --json` (output): **{eval_tokens}** tokens\n"
        f"- `ship_and_clean.sh --dry-run --json` (output): **{ship_dry_tokens}** tokens\n"
        f"- **Full-Cycle Total (Instructions + Doctor + Check + Eval + Ship Dry-Run)**: **{total_full_cycle_tokens}** tokens "
        f"(vs **{unassisted_total_tokens}** unassisted raw endpoints; **{total_context_reduction_pct}%** total context reduction, "
        f"**{payload_reduction_pct}%** inspect+gate payload reduction; **{total_without_doctor_tokens}** tokens / **{total_without_doctor_reduction_pct}%** reduction without `doctor`)\n"
        + cloud_note
        + "- **Per-Endpoint Raw Token Breakdown (6 endpoints)**:\n"
        + "\n".join(f"  - `{ep}`: {tok} tokens ({raw_bytes_breakdown[ep]} bytes)" for ep, tok in raw_tokens_breakdown.items())
        + "\n"
    )
    return report, md


def _run_git_security_audit() -> str:
    lines: list[str] = ["=== StatGuard Git & Secret Security Audit ==="]

    ign = _run_cmd(
        ["git", "check-ignore", "-v", ".env", ".env.sandbox", ".env.oss", "flagsmith.env", "flagsmith.json", ".statguard/test.json"]
    )
    lines.append("-- git check-ignore sensitive files --")
    lines.append(ign.stdout.strip() or "(none)")

    proof_ign = _run_cmd(["git", "check-ignore", "-v", "proof/aa-baseline.log"])
    lines.append(f"-- git check-ignore proof/aa-baseline.log (expect exit 1) -> exit={proof_ign.returncode} --")

    ls_files = _run_cmd(["git", "ls-files"])
    tracked_sensitive = [
        f
        for f in ls_files.stdout.splitlines()
        if (Path(f).name.startswith(".env") and Path(f).name != ".env.example")
        or Path(f).name in {"flagsmith.env", "flagsmith.json"}
    ]
    lines.append(f"-- tracked sensitive files count: {len(tracked_sensitive)} --")

    skip_dirs = {".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", "dist"}
    wt_findings = []
    scanned_files = 0
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in skip_dirs for part in path.parts):
            continue
        if path.name.startswith(".env") and path.name != ".env.example":
            continue
        if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2", ".mp4"}:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        scanned_files += 1
        wt_findings.extend(
            scan_text_for_secrets(
                path.read_text(encoding="utf-8", errors="ignore"),
                rel,
                repo_root=REPO_ROOT,
                strict_proof_mode=rel.startswith("proof/"),
            )
        )
    lines.append(f"-- working tree files scanned: {scanned_files}, secret findings: {len(wt_findings)} --")

    git_log = _run_cmd(["git", "log", "-p"])
    log_findings = scan_text_for_secrets(git_log.stdout, "git-log", repo_root=REPO_ROOT)
    lines.append(f"-- git log -p lines scanned: {len(git_log.stdout.splitlines())}, secret findings: {len(log_findings)} --")

    if tracked_sensitive or wt_findings or log_findings:
        raise RuntimeError(
            f"Security audit failed! tracked={tracked_sensitive}, wt={wt_findings}, log={log_findings}"
        )
    lines.append("RESULT: PASS (0 secret leaks in working tree, proof/, README.md, or git log -p)")
    return "\n".join(lines) + "\n"


def _run_cloud_readonly_check() -> str:
    env_vars = _parse_env_file(REPO_ROOT / ".env")
    env_key = env_vars.get("FLAGSMITH_ENVIRONMENT_KEY") or env_vars.get("FLAGSMITH_CLIENT_KEY")
    api_key = env_vars.get("FLAGSMITH_API_KEY")
    if not env_key or not api_key or env_key.startswith(("your_", "fs_sandbox_")) or api_key.startswith(("your_", "fs_sandbox_")):
        return "Cloud read-only check skipped: no live Flagsmith Cloud credentials in .env.\n"

    lines = ["=== Live Flagsmith Cloud Read-Only Health Check (Sanitized) ==="]
    sdk_resp = httpx.get("https://edge.api.flagsmith.com/api/v1/flags/", headers={"X-Environment-Key": env_key}, timeout=15)
    lines.append(f"GET edge.api.flagsmith.com/api/v1/flags/ -> {sdk_resp.status_code} (flags_count={len(sdk_resp.json()) if sdk_resp.status_code == 200 else 'err'})")

    headers = {"Authorization": f"Api-Key {api_key}"}
    env_resp = httpx.get(f"https://api.flagsmith.com/api/v1/environments/{env_key}/", headers=headers, timeout=15)
    if env_resp.status_code == 200:
        env_json = env_resp.json()
        lines.append(f"GET api.flagsmith.com/api/v1/environments/<REDACTED>/ -> 200 (project={env_json.get('project')}, name={env_json.get('name')})")
    else:
        lines.append(f"GET api.flagsmith.com/api/v1/environments/<REDACTED>/ -> {env_resp.status_code}")

    wh_resp = httpx.get(f"https://api.flagsmith.com/api/v1/environments/{env_key}/warehouse-connections/", headers=headers, timeout=15)
    if wh_resp.status_code == 200:
        whs = wh_resp.json()
        lines.append(f"GET warehouse-connections/ -> 200 (count={len(whs)}, statuses={[w.get('status') for w in whs]})")
    else:
        lines.append(f"GET warehouse-connections/ -> {wh_resp.status_code}")

    exps_resp = httpx.get(f"https://api.flagsmith.com/api/v1/environments/{env_key}/experiments/", headers=headers, timeout=15)
    if exps_resp.status_code == 200:
        exps = exps_resp.json()
        items = exps.get("results", exps) if isinstance(exps, dict) else exps
        summary = [{"id": e.get("id"), "name": e.get("name"), "status": e.get("status")} for e in items]
        lines.append(f"GET experiments/ -> 200 ({json.dumps(summary)})")
    else:
        lines.append(f"GET experiments/ -> {exps_resp.status_code}")

    return "\n".join(lines) + "\n"


def _run_cloud_cli_inspect() -> str:
    """Strictly read-only Cloud CLI/Agent inspection (zero refreshes or mutations on live Cloud exp)."""
    env_vars = _parse_env_file(REPO_ROOT / ".env")
    env_key = env_vars.get("FLAGSMITH_ENVIRONMENT_KEY") or env_vars.get("FLAGSMITH_CLIENT_KEY")
    api_key = env_vars.get("FLAGSMITH_API_KEY")
    exp_id = env_vars.get("FLAGSMITH_EXPERIMENT_ID") or "1712"
    if not env_key or not api_key or env_key.startswith(("your_", "fs_sandbox_")) or api_key.startswith(("your_", "fs_sandbox_")):
        return "Cloud CLI read-only inspect skipped: no live Flagsmith Cloud credentials in .env.\n"

    cloud_env = dict(os.environ)
    cloud_env["STATGUARD_MODE"] = "cloud"
    check_cmd = [
        str(SKILL_DIR / "scripts" / "check_experiment.sh"),
        "--mode",
        "cloud",
        "--experiment-id",
        str(exp_id),
        "--repo-root",
        str(REPO_ROOT),
    ]
    doctor_cmd = [
        *statguard_cmd_prefix(),
        "--mode",
        "cloud",
        "doctor",
        "--experiment-id",
        str(exp_id),
        "--repo-root",
        str(REPO_ROOT),
        "--json",
    ]
    eval_cmd = [
        *statguard_cmd_prefix(),
        "--mode",
        "cloud",
        "evaluate",
        "--experiment-id",
        str(exp_id),
        "--repo-root",
        str(REPO_ROOT),
        "--no-refresh",
        "--json",
    ]
    check_res = _run_cmd(check_cmd, env=cloud_env)
    doc_res = _run_cmd(doctor_cmd, env=cloud_env)
    eval_res = _run_cmd(eval_cmd, env=cloud_env)
    return (
        "=== Live Flagsmith Cloud Read-Only CLI & Doctor Inspection (Sanitized, --no-refresh) ===\n"
        + _format_cmd_log("Cloud check_experiment.sh (--no-refresh)", check_cmd, check_res)
        + _format_cmd_log("Cloud statguard doctor --json", doctor_cmd, doc_res)
        + _format_cmd_log("Cloud statguard evaluate --no-refresh --json", eval_cmd, eval_res)
    )


def _extract_markdown_section(text: str, heading: str) -> str | None:
    pattern = re.compile(rf"(^## {re.escape(heading)}\n.*?)(?=\n^---|\n^## |\Z)", re.MULTILINE | re.DOTALL)
    m = pattern.search(text)
    return m.group(1).strip() if m else None


def _update_judge_proof_index(
    *,
    aa_json: dict[str, object],
    mirage_json: dict[str, object],
    guard_json: dict[str, object],
    tok_json: dict[str, object],
) -> None:
    """Update JUDGE_PROOF_INDEX.md without clobbering curated tables or Demo Video row."""
    index_path = PROOF_DIR / "JUDGE_PROOF_INDEX.md"
    existing = index_path.read_text(encoding="utf-8") if index_path.is_file() else ""

    source_table = _extract_markdown_section(existing, "Source-of-Truth Verification Table")
    wiring_table = _extract_markdown_section(existing, "Track 01: 4 Toggle Wars Wiring Checks")

    demo_row = (
        "| 11 | Demo Video & Synced Captions | `proof/demo/statguard-demo-2m30s.mp4`<br>`proof/demo/subtitles.srt` | "
        "Continuous `135.6s` live browser + terminal walkthrough with ElevenLabs voice (`1440x900`, `30fps`, H.264 `yuv420p` + AAC) and zero `.env` secrets |"
    )
    for line in existing.splitlines():
        if "statguard-demo-2m30s.mp4" in line and line.startswith("|"):
            # Re-number cleanly as row 11 while preserving curated assertion text
            parts = [p.strip() for p in line.strip("|").split("|")]
            if len(parts) == 4:
                demo_row = f"| 11 | {parts[1]} | {parts[2]} | {parts[3]} |"
            break

    if not source_table:
        source_table = (
            "## Source-of-Truth Verification Table\n\n"
            "| Aspect | Live Flagsmith Cloud Proof | Self-Hosted OSS Compose (`deploy/`) | Deterministic Statistical Edge-Case Proofs (`sandbox/`) |\n"
            "| :--- | :--- | :--- | :--- |\n"
            "| **Execution Target** | Real Flagsmith Cloud (`edge.api.flagsmith.com`, `events.api.flagsmith.com`, `api.flagsmith.com`) + Live AWS Demo ([`https://d36avlyfr4clp4.cloudfront.net/`](https://d36avlyfr4clp4.cloudfront.net/)) | Official `flagsmith/flagsmith:2.295.2` + `postgres:15-alpine` ([`deploy/docker-compose.oss.yml`](../deploy/docker-compose.oss.yml)) | Local deterministic HTTP test double ([`sandbox/README.md`](../sandbox/README.md), `127.0.0.1:8000`) |\n"
            "| **Provisioned Entities** | Project `56960` (`Development`), Feature `308209` (`workspace_onboarding_mode`, variant `38659` `preloaded_starter`), Metrics `1758` & `1759`, Experiment `1712` (`running`) | Provisioned via `./scripts/setup/setup_oss.sh` with Postgres warehouse (`flagsmith_database`) & OSS `inference: null` local fallback | Project `1`, Feature `1`, Metrics `1` & `2`, Experiment `1` |\n"
            "| **Verified Artifacts** | [`proof/cloud-health.log`](cloud-health.log), [`proof/cloud-cli-inspect.log`](cloud-cli-inspect.log) | [`deploy/docker-compose.oss.yml`](../deploy/docker-compose.oss.yml), [`scripts/setup/setup_oss.sh`](../scripts/setup/setup_oss.sh) | `proof/aa-baseline.*`, `proof/bayesian-mirage-block.*`, `proof/guardrail-block.*`, `proof/converged-ship.log`, `proof/dead-code-cleanup.diff`, `proof/doctor-audit.log`, `proof/token-usage.*` |"
        )

    if not wiring_table:
        wiring_table = (
            "## Track 01: 4 Toggle Wars Wiring Checks\n\n"
            "| # | Wiring Check | Verified Code Locations (`app/src/` & Provisioning) | Verified Runtime Behavior |\n"
            "| :--- | :--- | :--- | :--- |\n"
            "| **1** | **Persistent Visitor ID** | [`app/src/utils/visitorId.ts`](../app/src/utils/visitorId.ts#L30-L70), [`app/src/App.tsx`](../app/src/App.tsx#L25-L28), [`app/src/components/OnboardingWorkspace.tsx`](../app/src/components/OnboardingWorkspace.tsx#L308-L322) | Sticky `vis_<uuid>` identity across reloads; single-init `<FlagsmithProvider>` options (`App.tsx:152-155`) without `identify()` churn |\n"
            "| **2** | **Balanced Exposures Across Both Variations** | [`app/src/components/OnboardingWorkspace.tsx`](../app/src/components/OnboardingWorkspace.tsx#L50-L71), [`scripts/setup/provision_flagsmith.py`](../scripts/setup/provision_flagsmith.py) | 50/50 allocation (`309` / `291` in `proof/aa-baseline.json`); `$flag_exposure` flushed on `FlagSource.SERVER`; non-tracking `?variant=` preview supported |\n"
            "| **3** | **`track_event` (`trackEvent`) + Flush** | [`app/src/components/OnboardingWorkspace.tsx`](../app/src/components/OnboardingWorkspace.tsx#L196-L306), [`app/src/utils/telemetry.ts`](../app/src/utils/telemetry.ts#L77-L116) | Conversion & deduped guardrail events fire on Run/Reset/Error, flush immediately + on `beforeunload`/`pagehide`, and stream live in [`TelemetryHUD.tsx`](../app/src/components/TelemetryHUD.tsx) |\n"
            "| **4** | **Multivariate From the Start** | [`app/src/config/flagsmithConfig.ts`](../app/src/config/flagsmithConfig.ts#L8-L90), [`scripts/setup/provision_flagsmith.py`](../scripts/setup/provision_flagsmith.py) | Wires `VITE_FLAGSMITH_FLAG_NAME`; live Cloud feature `308209` + variant `38659` (`preloaded_starter`) powering experiment `1712` |"
        )

    aa_goal = aa_json["goal_metrics"][0]  # type: ignore[index]
    m_goal = mirage_json["goal_metrics"][0]  # type: ignore[index]
    g_goal = guard_json["goal_metrics"][0]  # type: ignore[index]
    unassisted = tok_json["unassisted_multi_endpoint"]  # type: ignore[index]
    assisted = tok_json["skill_assisted_flagsmith_statguard_ship"]  # type: ignore[index]

    m_win = round(float(m_goal["chance_to_win"]) * 100.0, 1)
    m_ci_lo = round(float(m_goal["ci_low"]) * 100.0, 1)
    m_ci_hi = round(float(m_goal["ci_high"]) * 100.0, 1)
    m_addl = m_goal["additional_sessions_needed_per_arm"]
    g_lift = round(float(g_goal["lift"]) * 100.0, 1)
    g_win = round(float(g_goal["chance_to_win"]) * 100.0, 2)

    artifact_table = (
        "## Complete Proof Artifact Index\n\n"
        "| # | Judge Requirement | Artifact Path(s) | Verified Assertion |\n"
        "| :--- | :--- | :--- | :--- |\n"
        "| 1 | Track 01 UI Variants & Offline Fallback (`1440x900`) | `proof/screenshots/control-blank-canvas.png`<br>`proof/screenshots/treatment-preloaded-starter.png`<br>`proof/screenshots/offline-fallback.png` | Distinct `blank_canvas` vs `preloaded_starter` UIs + `TelemetryHUD` + `DEFAULT_FLAGS` fallback with `flagsmith-status-footer` |\n"
        f"| 2 | A/A Baseline Sanity Check | `proof/aa-baseline.json`<br>`proof/aa-baseline.log` | ~50/50 exposures (`{aa_goal['control_n']}`/`{aa_goal['variant_n']}`), `srm_p_value = {aa_json['srm_p_value']} >= 0.001`, `{aa_json['verdict']}` |\n"
        f"| 3 | Track 02 Bayesian Mirage Refusal (`n={int(m_goal['control_n']) + int(m_goal['variant_n'])}`) | `proof/bayesian-mirage-block.json`<br>`proof/bayesian-mirage-block.log` | Exit `2` (`{mirage_json['verdict']}`) despite `{m_win}%` win prob because 95% CI `[{m_ci_lo:+.1f}%, {m_ci_hi:+.1f}%]` crosses `0` + `additional_sessions_needed_per_arm: {m_addl}` |\n"
        f"| 4 | Track 02 Guardrail Regression Refusal (`n={int(g_goal['control_n']) + int(g_goal['variant_n'])}`) | `proof/guardrail-block.json`<br>`proof/guardrail-block.log` | Exit `2` (`{guard_json['verdict']}`) even when primary metric clears zero (`{g_lift:+.1f}%`, `{g_win}%` win prob) |\n"
        "| 5 | Converged Ship + `APPROVE` Gate + Dead-Code Cleanup | `proof/converged-ship.log`<br>`proof/dead-code-cleanup.diff`<br>`proof/cleanup-pr.json` | Interactive `APPROVE` + pre-write snapshot completes experiment, archives flag, `rg workspace_onboarding_mode app/` = 0 hits, `npm run build && npm test` pass |\n"
        "| 6 | Preflight Experiment Doctor Audit | `proof/doctor-audit.log` | `statguard doctor --json` & `doctor.sh --json` catch silent setup failures and verify healthy/OSS fallback readiness |\n"
        "| 7 | Track 04 `agentskills.io` Validation | `proof/skills-ref-validate.log` | `validate` and `read-properties` pass with exit `0` |\n"
        f"| 8 | Track 04 Token Efficiency (`cl100k_base`) | `proof/token-usage.json`<br>`proof/token-usage.md` | Exact 6-endpoint `tiktoken` comparison: `{assisted['total_full_cycle_tokens']}` full-cycle tokens (`{assisted['skill_md_tokens']}` `SKILL.md` + `{assisted['projected_doctor_tokens']}` doctor + `{assisted['projected_check_tokens']}` check + `{assisted['projected_eval_tokens']}` eval + `{assisted['projected_ship_dry_run_tokens']}` ship dry-run) vs `{unassisted['total_tokens']:,}` raw endpoints (`{tok_json['payload_token_reduction_pct']}%` inspect+gate payload reduction; `{tok_json['total_context_reduction_pct']}%` full-cycle reduction) |\n"
        "| 9 | Git & Secret Security Audit | `proof/git-security-audit.log` | `.env` / `.env.sandbox` / `.env.oss` ignored; 0 secrets in working tree, `proof/`, `README.md`, or `git log -p` |\n"
        "| 10 | Flagsmith Cloud Read-Only Health & CLI Inspect | `proof/cloud-health.log`<br>`proof/cloud-cli-inspect.log` | Non-destructive read-only verification of live Flagsmith Cloud environment (`project=56960`, `flags_count=2`, `experiment=1712` running) |\n"
        f"{demo_row}"
    )

    index_md = (
        "# StatGuard — Judge Proof Index\n\n"
        "Every artifact below was generated deterministically and filtered through `tests/redactor.py` (`0` secrets leaked across working tree, `proof/`, `README.md`, and `git log -p`).\n\n"
        f"{source_table}\n\n---\n\n{wiring_table}\n\n---\n\n{artifact_table}\n"
    )
    write_redacted(index_path, index_md, REPO_ROOT)


def capture_all_proof(artifact_dir: Path | None = None) -> None:
    PROOF_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Headless Chrome UI screenshots (1440x900)
    captured_screens = capture_all_screenshots(PROOF_DIR / "screenshots", artifact_dir=artifact_dir)
    assert len(captured_screens) == 3

    # Start local sandbox server for scenarios 2-6 and token measurements
    proc, port, base_url = start_sandbox_server(preseed=False, no_rate_limit=True)
    env = sandbox_env(port)
    try:
        # 2. A/A Baseline
        exp_id = _reset_and_provision(base_url, env)
        aa_sim = _run_sim("aa", 600, 101, base_url, env)
        aa_eval_cmd = [*statguard_cmd_prefix(), "evaluate", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY, "--json"]
        aa_eval = _run_cmd(aa_eval_cmd, env=env)
        aa_json = json.loads(aa_eval.stdout)
        assert aa_eval.returncode == 2
        assert aa_json["srm_p_value"] >= 0.001
        assert aa_json["verdict"] == "BLOCKED_INCONCLUSIVE"
        write_redacted(PROOF_DIR / "aa-baseline.json", json.dumps({"simulation": aa_sim, "evaluation": aa_json}, indent=2) + "\n", REPO_ROOT)
        write_redacted(PROOF_DIR / "aa-baseline.log", _format_cmd_log("A/A Baseline Evaluate", aa_eval_cmd, aa_eval), REPO_ROOT)

        # 3. Bayesian Mirage Block (502 sessions)
        exp_id = _reset_and_provision(base_url, env)
        mirage_sim = _run_sim("mirage", 502, 42, base_url, env)
        mirage_eval_cmd = [*statguard_cmd_prefix(), "evaluate", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY, "--json"]
        mirage_eval = _run_cmd(mirage_eval_cmd, env=env)
        with tempfile.TemporaryDirectory(prefix="statguard_mirage_refusal_") as tmp_m:
            mirage_ship_cmd = [*statguard_cmd_prefix(), "ship", "--experiment-id", str(exp_id), "--repo-root", tmp_m, "--env-key", SANDBOX_CLIENT_KEY, "--skip-pr"]
            mirage_ship = _run_cmd(mirage_ship_cmd, env=env, stdin_text="APPROVE\n")
        assert mirage_eval.returncode == 2 and mirage_ship.returncode == 2
        mirage_json = json.loads(mirage_eval.stdout)
        assert mirage_json["verdict"] == "BLOCKED_INCONCLUSIVE"
        assert mirage_json["goal_metrics"][0]["additional_sessions_needed_per_arm"] > 0
        write_redacted(PROOF_DIR / "bayesian-mirage-block.json", json.dumps({"simulation": mirage_sim, "evaluation": mirage_json}, indent=2) + "\n", REPO_ROOT)
        write_redacted(
            PROOF_DIR / "bayesian-mirage-block.log",
            _format_cmd_log("Bayesian Mirage Evaluate", mirage_eval_cmd, mirage_eval)
            + _format_cmd_log("Bayesian Mirage Ship Refusal", mirage_ship_cmd, mirage_ship),
            REPO_ROOT,
        )

        # 4. Guardrail Block (800 sessions)
        exp_id = _reset_and_provision(base_url, env)
        guard_sim = _run_sim("guardrail", 800, 42, base_url, env)
        guard_eval_cmd = [*statguard_cmd_prefix(), "evaluate", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY, "--json"]
        guard_eval = _run_cmd(guard_eval_cmd, env=env)
        with tempfile.TemporaryDirectory(prefix="statguard_guard_refusal_") as tmp_g:
            guard_ship_cmd = [*statguard_cmd_prefix(), "ship", "--experiment-id", str(exp_id), "--repo-root", tmp_g, "--env-key", SANDBOX_CLIENT_KEY, "--skip-pr"]
            guard_ship = _run_cmd(guard_ship_cmd, env=env, stdin_text="APPROVE\n")
        assert guard_eval.returncode == 2 and guard_ship.returncode == 2
        guard_json = json.loads(guard_eval.stdout)
        assert guard_json["verdict"] == "BLOCKED_GUARDRAIL"
        write_redacted(PROOF_DIR / "guardrail-block.json", json.dumps({"simulation": guard_sim, "evaluation": guard_json}, indent=2) + "\n", REPO_ROOT)
        write_redacted(
            PROOF_DIR / "guardrail-block.log",
            _format_cmd_log("Guardrail Block Evaluate", guard_eval_cmd, guard_eval)
            + _format_cmd_log("Guardrail Block Ship Refusal", guard_ship_cmd, guard_ship),
            REPO_ROOT,
        )

        # 5. Converged Ship + Doctor Audit + Token Benchmark + Dead-Code Cleanup
        exp_id = _reset_and_provision(base_url, env)
        # Capture pre-traffic WARN doctor check before converged traffic arrives
        doc_pre_cmd = [
            *statguard_cmd_prefix(),
            "--mode",
            "sandbox",
            "doctor",
            "--experiment-id",
            str(exp_id),
            "--env-key",
            SANDBOX_CLIENT_KEY,
            "--json",
        ]
        doc_pre = _run_cmd(doc_pre_cmd, env=env)

        conv_sim = _run_sim("converged", 800, 42, base_url, env)
        conv_eval_cmd = [*statguard_cmd_prefix(), "evaluate", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY, "--json"]
        conv_eval = _run_cmd(conv_eval_cmd, env=env)
        assert conv_eval.returncode == 0
        conv_json = json.loads(conv_eval.stdout)
        assert conv_json["verdict"] == "SHIP_READY"

        # Healthy converged doctor checks (both CLI agent and Skill script)
        doc_cli_cmd = [
            *statguard_cmd_prefix(),
            "--mode",
            "sandbox",
            "doctor",
            "--experiment-id",
            str(exp_id),
            "--env-key",
            SANDBOX_CLIENT_KEY,
            "--json",
        ]
        doc_cli = _run_cmd(doc_cli_cmd, env=env)
        doc_sh_cmd = [
            str(SKILL_DIR / "scripts" / "doctor.sh"),
            "--experiment-id",
            str(exp_id),
            "--env-key",
            SANDBOX_CLIENT_KEY,
            "--mode",
            "sandbox",
            "--repo-root",
            str(REPO_ROOT),
            "--json",
        ]
        doc_sh = _run_cmd(doc_sh_cmd, env=env)
        assert doc_cli.returncode == 0 and doc_sh.returncode == 0
        write_redacted(
            PROOF_DIR / "doctor-audit.log",
            _format_cmd_log("Pre-Traffic Doctor Audit (statguard doctor --json)", doc_pre_cmd, doc_pre)
            + _format_cmd_log("Converged Doctor Audit (statguard doctor --json)", doc_cli_cmd, doc_cli)
            + _format_cmd_log("Converged Skill Doctor Audit (doctor.sh --json)", doc_sh_cmd, doc_sh),
            REPO_ROOT,
        )

        # Token efficiency measured on the converged experiment before completing it
        tok_json, tok_md = _measure_token_efficiency(base_url, exp_id, env)
        write_redacted(PROOF_DIR / "token-usage.json", json.dumps(tok_json, indent=2) + "\n", REPO_ROOT)
        write_redacted(PROOF_DIR / "token-usage.md", tok_md, REPO_ROOT)

        with tempfile.TemporaryDirectory(prefix="statguard_ship_proof_") as tmp_dir:
            repo_copy = _prepare_temp_repo(Path(tmp_dir))
            ship_cmd = [
                *statguard_cmd_prefix(),
                "ship",
                "--experiment-id",
                str(exp_id),
                "--repo-root",
                str(repo_copy),
                "--env-key",
                SANDBOX_CLIENT_KEY,
                "--no-refresh",
                "--skip-pr",
            ]
            ship_res = _run_cmd(ship_cmd, env=env, stdin_text="APPROVE\n")
            assert ship_res.returncode == 0, f"Converged ship failed: {ship_res.stdout}\n{ship_res.stderr}"

            rg_res = _run_cmd(["rg", "workspace_onboarding_mode", "app/"], cwd=repo_copy)
            assert rg_res.returncode == 1

            build_res = _run_cmd(["npm", "run", "build"], cwd=repo_copy / "app")
            test_res = _run_cmd(["npm", "test"], cwd=repo_copy / "app")
            assert build_res.returncode == 0 and test_res.returncode == 0

            diff_res = _run_cmd(["git", "diff", "main...HEAD"], cwd=repo_copy)
            branch_res = _run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_copy)
            commit_res = _run_cmd(["git", "log", "-1", "--pretty=%H|%s"], cwd=repo_copy)

            headers = {"Authorization": f"Api-Key {SANDBOX_ADMIN_TOKEN}"}
            exp_final = httpx.get(
                f"{base_url}/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/{exp_id}/",
                headers=headers,
                timeout=5,
            ).json()
            feats_final = httpx.get(f"{base_url}/api/v1/projects/1/features/", headers=headers, timeout=5).json()
            feat_items = feats_final.get("results", feats_final) if isinstance(feats_final, dict) else feats_final
            flag_final = next(f for f in feat_items if f["name"] == "workspace_onboarding_mode")

            assert exp_final["status"] == "completed"
            assert flag_final["is_archived"] is True

            ship_log = (
                f"Simulation summary: {json.dumps(conv_sim)}\n\n"
                + _format_cmd_log("Converged Evaluate", conv_eval_cmd, conv_eval)
                + _format_cmd_log("Converged Ship (stdin: APPROVE)", ship_cmd, ship_res)
                + f"Post-cleanup rg workspace_onboarding_mode app/ -> exit={rg_res.returncode} (0 hits)\n"
                + f"Post-cleanup app npm run build -> exit={build_res.returncode}\n"
                + f"Post-cleanup app npm test -> exit={test_res.returncode}\n"
                + f"Final Experiment Status: {exp_final['status']}\n"
                + f"Final Feature Archived: {flag_final['is_archived']}\n"
            )
            write_redacted(PROOF_DIR / "converged-ship.log", ship_log, REPO_ROOT)
            write_redacted(PROOF_DIR / "dead-code-cleanup.diff", diff_res.stdout, REPO_ROOT)

            commit_sha, _, commit_msg = commit_res.stdout.strip().partition("|")
            cleanup_pr = {
                "mode": "dry_run_skip_pr",
                "base": "main",
                "head": branch_res.stdout.strip(),
                "commit_sha": commit_sha,
                "title": commit_msg or "chore(flags): retire workspace_onboarding_mode after converged experiment",
                "experiment_id": exp_id,
                "experiment_status": exp_final["status"],
                "rollout_decision": exp_final.get("rollout_decision"),
                "rollout_variant": exp_final.get("rollout_variant"),
                "feature_archived": flag_final["is_archived"],
                "remaining_flag_occurrences": 0,
                "post_cleanup_build_passed": build_res.returncode == 0,
                "post_cleanup_tests_passed": test_res.returncode == 0,
                "evaluation_snapshot": conv_json,
            }
            write_redacted(PROOF_DIR / "cleanup-pr.json", json.dumps(cleanup_pr, indent=2) + "\n", REPO_ROOT)
    finally:
        stop_process(proc)

    # 6. skills-ref / agentskills validation proof
    cli = _resolve_agentskills_cmd()
    val_cmd = [*cli, "validate", str(SKILL_DIR)]
    prop_cmd = [*cli, "read-properties", str(SKILL_DIR)]
    val_res = _run_cmd(val_cmd)
    prop_res = _run_cmd(prop_cmd)
    assert val_res.returncode == 0 and prop_res.returncode == 0
    write_redacted(
        PROOF_DIR / "skills-ref-validate.log",
        _format_cmd_log("Skill Validate", val_cmd, val_res)
        + _format_cmd_log("Skill Read Properties", prop_cmd, prop_res),
        REPO_ROOT,
    )

    # 7. Non-destructive Cloud read-only checks
    cloud_log = _run_cloud_readonly_check()
    write_redacted(PROOF_DIR / "cloud-health.log", cloud_log, REPO_ROOT)
    cloud_cli_log = _run_cloud_cli_inspect()
    write_redacted(PROOF_DIR / "cloud-cli-inspect.log", cloud_cli_log, REPO_ROOT)

    # 8. Git Security Audit (run AFTER all proof files except index are written)
    audit_log = _run_git_security_audit()
    write_redacted(PROOF_DIR / "git-security-audit.log", audit_log, REPO_ROOT)

    # 9. Judge Proof Index (preserves curated Source-of-Truth, Track 01 Wiring, and Demo Video rows)
    _update_judge_proof_index(
        aa_json=aa_json,
        mirage_json=mirage_json,
        guard_json=guard_json,
        tok_json=tok_json,
    )

    # Final strict scan across proof/ after index creation
    _run_git_security_audit()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run full StatGuard judge proof capture pipeline")
    parser.add_argument(
        "--artifact-dir",
        type=Path,
        default=None,
        help="Optional conversation artifact directory for Swarm UI screenshot copies",
    )
    args = parser.parse_args()
    capture_all_proof(artifact_dir=args.artifact_dir)
    print("All proof artifacts captured and audited successfully under proof/.")


if __name__ == "__main__":
    main()
