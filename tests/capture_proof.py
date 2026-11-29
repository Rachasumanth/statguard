"""Full judge-proof artifact capture pipeline for StatGuard + Workspace Sandbox."""

from __future__ import annotations

import argparse
import json
import os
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
            if n in {".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", "dist", "proof"}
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


def _measure_token_efficiency(base_url: str, exp_id: int, env: dict[str, str]) -> tuple[dict[str, object], str]:
    """Compare raw unprojected multi-endpoint Flagsmith JSON vs skill `--json --jq` outputs using tiktoken."""
    enc = tiktoken.get_encoding("cl100k_base")
    headers = {"Authorization": f"Api-Key {SANDBOX_ADMIN_TOKEN}"}

    # Unassisted workflow: agent fetches full unprojected responses from Flagsmith Management API
    raw_endpoints = [
        f"/api/v1/environments/{SANDBOX_CLIENT_KEY}/",
        "/api/v1/projects/1/features/",
        f"/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/{exp_id}/",
        f"/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/{exp_id}/results/",
        f"/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/{exp_id}/exposures/",
    ]
    raw_payloads: dict[str, str] = {}
    raw_tokens_breakdown: dict[str, int] = {}
    raw_bytes_breakdown: dict[str, int] = {}

    for ep in raw_endpoints:
        resp = httpx.get(f"{base_url}{ep}", headers=headers, timeout=5)
        resp.raise_for_status()
        body = redact_text(json.dumps(resp.json(), indent=2), REPO_ROOT)
        raw_payloads[ep] = body
        raw_tokens_breakdown[ep] = len(enc.encode(body))
        raw_bytes_breakdown[ep] = len(body.encode("utf-8"))

    unassisted_total_tokens = sum(raw_tokens_breakdown.values())
    unassisted_total_bytes = sum(raw_bytes_breakdown.values())

    # Skill-assisted workflow: SKILL.md + compact --json --jq script outputs
    skill_md = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    skill_md_tokens = len(enc.encode(skill_md))

    check_script = SKILL_DIR / "scripts" / "check_experiment.sh"
    eval_script = SKILL_DIR / "scripts" / "evaluate_gate.sh"
    ship_script = SKILL_DIR / "scripts" / "ship_and_clean.sh"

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

    check_tokens = len(enc.encode(projected_check))
    eval_tokens = len(enc.encode(projected_eval))
    ship_dry_tokens = len(enc.encode(projected_ship_dry))

    assisted_payload_tokens = check_tokens + eval_tokens
    assisted_payload_bytes = len(projected_check.encode("utf-8")) + len(projected_eval.encode("utf-8"))
    full_cycle_payload_tokens = assisted_payload_tokens + ship_dry_tokens
    full_cycle_payload_bytes = assisted_payload_bytes + len(projected_ship_dry.encode("utf-8"))

    # Compare data-plane context tokens AND total workflow context tokens (including SKILL.md)
    payload_reduction_pct = round(
        (1.0 - (assisted_payload_tokens / max(1, unassisted_total_tokens))) * 100.0,
        2,
    )
    full_cycle_payload_reduction_pct = round(
        (1.0 - (full_cycle_payload_tokens / max(1, unassisted_total_tokens))) * 100.0,
        2,
    )
    total_assisted_with_skill = skill_md_tokens + assisted_payload_tokens
    total_full_cycle_tokens = skill_md_tokens + full_cycle_payload_tokens
    total_context_reduction_pct = round(
        (1.0 - (total_full_cycle_tokens / max(1, unassisted_total_tokens))) * 100.0,
        2,
    )

    report: dict[str, object] = {
        "tokenizer": "cl100k_base",
        "unassisted_multi_endpoint": {
            "endpoints": raw_tokens_breakdown,
            "bytes_breakdown": raw_bytes_breakdown,
            "total_tokens": unassisted_total_tokens,
            "total_bytes": unassisted_total_bytes,
        },
        "skill_assisted_flagsmith_statguard_ship": {
            "skill_md_tokens": skill_md_tokens,
            "projected_check_tokens": check_tokens,
            "projected_eval_tokens": eval_tokens,
            "projected_ship_dry_run_tokens": ship_dry_tokens,
            "payload_only_tokens": assisted_payload_tokens,
            "payload_only_bytes": assisted_payload_bytes,
            "full_cycle_payload_tokens": full_cycle_payload_tokens,
            "full_cycle_payload_bytes": full_cycle_payload_bytes,
            "total_with_skill_md_tokens": total_assisted_with_skill,
            "total_full_cycle_tokens": total_full_cycle_tokens,
        },
        "payload_token_reduction_pct": payload_reduction_pct,
        "full_cycle_payload_reduction_pct": full_cycle_payload_reduction_pct,
        "total_context_reduction_pct": total_context_reduction_pct,
        "tokens_saved_payload_only": unassisted_total_tokens - assisted_payload_tokens,
        "tokens_saved_full_cycle_with_skill": unassisted_total_tokens - total_full_cycle_tokens,
    }

    md = (
        "# Track 04 Token-Efficiency Measurement (`cl100k_base`)\n\n"
        "Measured against live Sandbox API payloads using `tiktoken` (`cl100k_base`).\n\n"
        "## Comparison Summary\n\n"
        "| Workflow | Payload Tokens | Skill Instruction Tokens (`SKILL.md`) | Total Context Tokens | Payload Bytes |\n"
        "| :--- | ---: | ---: | ---: | ---: |\n"
        f"| Unassisted Multi-Endpoint Raw Flagsmith JSON | {unassisted_total_tokens} | 0 | {unassisted_total_tokens} | {unassisted_total_bytes} |\n"
        f"| `flagsmith-statguard-ship` (inspect + gate) | {assisted_payload_tokens} | {skill_md_tokens} | {total_assisted_with_skill} | {assisted_payload_bytes} |\n"
        f"| `flagsmith-statguard-ship` (full cycle w/ `ship --dry-run`) | {full_cycle_payload_tokens} | {skill_md_tokens} | {total_full_cycle_tokens} | {full_cycle_payload_bytes} |\n\n"
        "## Itemized Token Breakdown (`cl100k_base`)\n\n"
        f"- `SKILL.md` (input instructions): **{skill_md_tokens}** tokens\n"
        f"- `check_experiment.sh` (output): **{check_tokens}** tokens\n"
        f"- `evaluate_gate.sh --json` (output): **{eval_tokens}** tokens\n"
        f"- `ship_and_clean.sh --dry-run --json` (output): **{ship_dry_tokens}** tokens\n"
        f"- **Full-Cycle Total (Instructions + All 3 Script Outputs)**: **{total_full_cycle_tokens}** tokens "
        f"(vs **{unassisted_total_tokens}** unassisted raw endpoints; **{total_context_reduction_pct}%** total context reduction, "
        f"**{payload_reduction_pct}%** inspect+gate payload reduction)\n"
        "- **Per-Endpoint Raw Token Breakdown**:\n"
        + "\n".join(f"  - `{ep}`: {tok} tokens ({raw_bytes_breakdown[ep]} bytes)" for ep, tok in raw_tokens_breakdown.items())
        + "\n"
    )
    return report, md


def _run_git_security_audit() -> str:
    lines: list[str] = ["=== StatGuard Git & Secret Security Audit ==="]

    ign = _run_cmd(["git", "check-ignore", "-v", ".env", ".env.sandbox", "flagsmith.env", "flagsmith.json"])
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
        if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2"}:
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


def capture_all_proof(artifact_dir: Path | None = None) -> None:
    PROOF_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Headless Chrome UI screenshots (1440x900)
    captured_screens = capture_all_screenshots(PROOF_DIR / "screenshots", artifact_dir=artifact_dir)
    assert len(captured_screens) == 3

    # Start local sandbox server for scenarios 2-5 and token measurements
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
        mirage_ship_cmd = [*statguard_cmd_prefix(), "ship", "--experiment-id", str(exp_id), "--repo-root", str(REPO_ROOT), "--env-key", SANDBOX_CLIENT_KEY, "--skip-pr"]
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
        guard_ship_cmd = [*statguard_cmd_prefix(), "ship", "--experiment-id", str(exp_id), "--repo-root", str(REPO_ROOT), "--env-key", SANDBOX_CLIENT_KEY, "--skip-pr"]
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

        # 5. Converged Ship + Interactive APPROVE + Dead-Code Cleanup (isolated temp git repo)
        exp_id = _reset_and_provision(base_url, env)
        conv_sim = _run_sim("converged", 800, 42, base_url, env)
        conv_eval_cmd = [*statguard_cmd_prefix(), "evaluate", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY, "--json"]
        conv_eval = _run_cmd(conv_eval_cmd, env=env)
        assert conv_eval.returncode == 0
        conv_json = json.loads(conv_eval.stdout)
        assert conv_json["verdict"] == "SHIP_READY"

        # 7. Token efficiency measured on the converged experiment before completing it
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

    # Non-destructive Cloud read-only check
    cloud_log = _run_cloud_readonly_check()
    write_redacted(PROOF_DIR / "cloud-health.log", cloud_log, REPO_ROOT)

    # 8. Git Security Audit (run AFTER all proof files except index are written)
    audit_log = _run_git_security_audit()
    write_redacted(PROOF_DIR / "git-security-audit.log", audit_log, REPO_ROOT)

    # 9. Judge Proof Index
    index_md = (
        "# StatGuard + Workspace Sandbox — Judge Proof Index\n\n"
        "Every artifact below was generated deterministically and filtered through `tests/redactor.py`.\n\n"
        "| # | Judge Requirement | Artifact Path(s) | Verified Assertion |\n"
        "| :--- | :--- | :--- | :--- |\n"
        "| 1 | Track 01 UI Variants & Offline Fallback (`1440x900`) | `proof/screenshots/control-blank-canvas.png`<br>`proof/screenshots/treatment-preloaded-starter.png`<br>`proof/screenshots/offline-fallback.png` | Distinct `blank_canvas` vs `preloaded_starter` UIs + `DEFAULT_FLAGS` fallback with `flagsmith-status-footer` |\n"
        "| 2 | A/A Baseline Sanity Check | `proof/aa-baseline.json`<br>`proof/aa-baseline.log` | ~50/50 exposures, `srm_p_value >= 0.001`, `BLOCKED_INCONCLUSIVE` |\n"
        "| 3 | Track 02 Bayesian Mirage Refusal (`n=502`) | `proof/bayesian-mirage-block.json`<br>`proof/bayesian-mirage-block.log` | Exit `2` (`BLOCKED_INCONCLUSIVE`) despite ~84% win prob because 95% CI crosses 0 + `additional_sessions_needed_per_arm` |\n"
        "| 4 | Track 02 Guardrail Regression Refusal (`n=800`) | `proof/guardrail-block.json`<br>`proof/guardrail-block.log` | Exit `2` (`BLOCKED_GUARDRAIL`) even when primary metric clears zero |\n"
        "| 5 | Converged Ship + `APPROVE` Gate + Dead-Code Cleanup | `proof/converged-ship.log`<br>`proof/dead-code-cleanup.diff`<br>`proof/cleanup-pr.json` | Interactive `APPROVE` completes experiment, archives flag, `rg workspace_onboarding_mode app/` = 0 hits, `npm run build && npm test` pass |\n"
        "| 6 | Track 04 `agentskills.io` Validation | `proof/skills-ref-validate.log` | `validate` and `read-properties` pass with exit `0` |\n"
        "| 7 | Track 04 Token Efficiency (`cl100k_base`) | `proof/token-usage.json`<br>`proof/token-usage.md` | Exact `tiktoken` comparison of raw multi-endpoint Flagsmith JSON vs `--json --jq` scripts |\n"
        "| 8 | Git & Secret Security Audit | `proof/git-security-audit.log` | `.env` / `.env.sandbox` ignored; 0 secrets in working tree, `proof/`, `README.md`, or `git log -p` |\n"
        "| 9 | Flagsmith Cloud Read-Only Health Check | `proof/cloud-health.log` | Non-destructive verification of live Flagsmith Cloud environment & warehouse status |\n"
    )
    write_redacted(PROOF_DIR / "JUDGE_PROOF_INDEX.md", index_md, REPO_ROOT)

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
