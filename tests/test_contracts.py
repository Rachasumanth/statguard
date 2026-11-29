"""Contract, parity, security-redaction, and skill-compliance tests for StatGuard."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import time
from pathlib import Path
from statistics import NormalDist

import httpx
import pytest

from tests.conftest import (
    APP_DIR,
    PROOF_DIR,
    REPO_ROOT,
    SANDBOX_ADMIN_TOKEN,
    SANDBOX_CLIENT_KEY,
    SANDBOX_DIR,
    SKILL_DIR,
    TRAFFIC_DIR,
    start_sandbox_server,
    stop_process,
)
from tests.redactor import redact_text, scan_text_for_secrets

Z_95 = 1.959963984540054


def _reference_compare_to_control(
    control_n: int,
    control_sum: float,
    control_sum_sq: float,
    variant_n: int,
    variant_sum: float,
    variant_sum_sq: float,
    *,
    aggregation: str = "occurrence",
    direction: str = "up",
) -> dict[str, float] | None:
    if control_n < 50 or variant_n < 50:
        return None
    if aggregation == "occurrence" and (control_sum < 5 or variant_sum < 5):
        return None
    control_mean = control_sum / control_n
    variant_mean = variant_sum / variant_n
    if control_mean <= 0:
        return None
    control_var = max(0.0, (control_sum_sq - (control_sum**2) / control_n) / (control_n - 1))
    variant_var = max(0.0, (variant_sum_sq - (variant_sum**2) / variant_n) / (variant_n - 1))
    lift = (variant_mean - control_mean) / control_mean
    se = math.sqrt((variant_var / variant_n) / (control_mean**2) + ((variant_mean**2) * (control_var / control_n)) / (control_mean**4))
    if se <= 0:
        return None
    ci_low = lift - Z_95 * se
    ci_high = lift + Z_95 * se
    p_pos = NormalDist().cdf(lift / se)
    chance_to_win = p_pos if direction == "up" else (1.0 - p_pos)
    return {
        "lift": lift,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "chance_to_win": chance_to_win,
    }


def _reference_srm_p_value_two_arm(count_a: int, count_b: int) -> float | None:
    total = count_a + count_b
    if total < 100:
        return None
    expected = total / 2.0
    chi2 = ((count_a - expected) ** 2) / expected + ((count_b - expected) ** 2) / expected
    return math.erfc(math.sqrt(chi2 / 2.0))


def _resolve_agentskills_cmd() -> list[str]:
    if shutil.which("skills-ref"):
        return ["skills-ref"]
    if shutil.which("agentskills"):
        return ["agentskills"]
    return ["uvx", "--from", "skills-ref==0.1.1", "agentskills"]


def test_secret_redactor_strips_tokens_and_headers() -> None:
    fake_server = "ser." + "liveSecretToken123456"
    fake_api_key = "zLTQ" + "cpcoLiveOrgSecretValue987"
    fake_client_key = "fakeLiveClientKey123456"
    fake_elevenlabs = "sk_" + "0123456789abcdef0123456789abcdef01234567"
    sample = (
        f"Authorization: Api-Key {fake_api_key}\n"
        f"xi-api-key: {fake_elevenlabs}\n"
        f"FLAGSMITH_API_KEY={fake_api_key}\n"
        f"ELEVENLABS_API_KEY={fake_elevenlabs}\n"
        f"FLAGSMITH_SERVER_KEY={fake_server}\n"
        f"VITE_FLAGSMITH_ENV_KEY={fake_client_key}\n"
        f"OTHER_KEY={fake_server}\n"
        f"RAW_ELEVEN={fake_elevenlabs}\n"
        "SAFE=fs_sandbox_client_key\n"
    )
    redacted = redact_text(sample, repo_root=REPO_ROOT)
    assert fake_server not in redacted
    assert fake_api_key not in redacted
    assert fake_client_key not in redacted
    assert fake_elevenlabs not in redacted
    assert "Authorization: Api-Key <REDACTED>" in redacted
    assert "xi-api-key: <REDACTED>" in redacted
    assert "FLAGSMITH_API_KEY=<REDACTED>" in redacted
    assert "ELEVENLABS_API_KEY=<REDACTED>" in redacted
    assert "FLAGSMITH_SERVER_KEY=<REDACTED>" in redacted
    assert "VITE_FLAGSMITH_ENV_KEY=<REDACTED>" in redacted
    assert "OTHER_KEY=ser.<REDACTED>" in redacted
    assert "RAW_ELEVEN=sk_<REDACTED>" in redacted
    assert "SAFE=fs_sandbox_client_key" in redacted

    findings_clean = scan_text_for_secrets(redacted, "memory://redacted", strict_proof_mode=True)
    assert findings_clean == []

    findings_dirty = scan_text_for_secrets(sample, "memory://dirty", strict_proof_mode=True)
    assert len(findings_dirty) >= 6


def test_git_security_and_working_tree_clean_of_secrets() -> None:
    # 1. Verify .gitignore excludes .env and .env.sandbox while allowing proof/*.log
    gitignore_check = subprocess.run(
        ["git", "check-ignore", ".env", ".env.sandbox", "flagsmith.env", "flagsmith.json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    ignored = set(gitignore_check.stdout.splitlines())
    assert {".env", ".env.sandbox", "flagsmith.env", "flagsmith.json"}.issubset(ignored)

    proof_log_check = subprocess.run(
        ["git", "check-ignore", "proof/aa-baseline.log", "proof/nested/test.log"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proof_log_check.returncode == 1

    # 2. Verify no tracked .env* (except .env.example)
    ls_files = subprocess.run(
        ["git", "ls-files"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    tracked = ls_files.stdout.splitlines()
    for rel in tracked:
        name = Path(rel).name
        if name.startswith(".env") and name != ".env.example":
            pytest.fail(f"Sensitive env file is tracked in git: {rel}")
        assert name not in {"flagsmith.env", "flagsmith.json"}

    # 3. Scan working tree (excluding .env*, .git, node_modules, .venv)
    skip_dirs = {".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", "dist"}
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
        is_proof = rel.startswith("proof/")
        text = path.read_text(encoding="utf-8", errors="ignore")
        findings = scan_text_for_secrets(
            text,
            rel,
            repo_root=REPO_ROOT,
            strict_proof_mode=is_proof,
        )
        assert findings == [], f"Secret findings in {rel}: {findings}"

    # 4. Scan full git log -p
    git_log = subprocess.run(
        ["git", "log", "-p"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    log_findings = scan_text_for_secrets(git_log.stdout, "git-log", repo_root=REPO_ROOT)
    assert log_findings == [], f"Secret findings in git log -p: {log_findings}"


def test_package_manifests_and_marker_contracts() -> None:
    app_pkg = json.loads((APP_DIR / "package.json").read_text(encoding="utf-8"))
    app_deps = {**app_pkg.get("dependencies", {}), **app_pkg.get("devDependencies", {})}
    assert "@flagsmith/flagsmith" in app_deps
    assert "workspace_onboarding_mode" not in (APP_DIR / "package.json").read_text(encoding="utf-8")
    assert "workspace_onboarding_mode" not in (APP_DIR / "index.html").read_text(encoding="utf-8")

    # Verify standardized Janitor markers and verification footer exist in app/src
    app_src = "\n".join(
        p.read_text(encoding="utf-8")
        for p in (APP_DIR / "src").rglob("*")
        if p.is_file() and p.suffix in {".ts", ".tsx"}
    )
    assert "@statguard-flag-select-start: workspace_onboarding_mode" in app_src
    assert "@statguard-flag-variant: active" in app_src
    assert "@statguard-flag-variant: preloaded_starter" in app_src
    assert "@statguard-flag-variant: blank_canvas" in app_src
    assert "@statguard-flag-select-end: workspace_onboarding_mode" in app_src
    assert "flagsmith-status-footer" in app_src
    assert "flagsmith-telemetry-hud" in app_src
    assert "PREVIEW OVERRIDE (non-tracking)" in app_src

    traffic_pkg = json.loads((TRAFFIC_DIR / "package.json").read_text(encoding="utf-8"))
    traffic_deps = traffic_pkg.get("dependencies", {})
    assert "@flagsmith/nodejs" in traffic_deps
    assert "flagsmith-nodejs" not in traffic_deps


def test_skill_frontmatter_and_agentskills_validate() -> None:
    skill_md = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert skill_md.startswith("---\n"), "SKILL.md must start at byte 0 with ---"
    parts = skill_md.split("---\n", 2)
    assert len(parts) == 3
    frontmatter_lines = [ln for ln in parts[1].splitlines() if ln.strip() and not ln.strip().startswith("#")]
    allowed_keys = {"name", "description", "license", "allowed-tools", "metadata", "compatibility"}
    seen_keys: dict[str, str] = {}
    for ln in frontmatter_lines:
        if not ln.startswith((" ", "\t", "-")) and ":" in ln:
            k, v = ln.split(":", 1)
            key = k.strip()
            assert key in allowed_keys, f"Disallowed SKILL.md frontmatter key: {key}"
            seen_keys[key] = v.strip().strip('"').strip("'")

    assert seen_keys.get("name") == "flagsmith-statguard-ship"
    desc = seen_keys.get("description", "")
    assert 1 <= len(desc) <= 1024
    assert len(parts[2].splitlines()) < 300

    cmd = [*_resolve_agentskills_cmd(), "validate", str(SKILL_DIR)]
    res = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"Skill validation failed: {res.stdout}\n{res.stderr}"


def test_sandbox_bayesian_stats_parity(ensure_sandbox_importable: None) -> None:
    from sandbox import stats as sb_stats

    assert sb_stats.RESULTS_MIN_IDENTITIES_PER_VARIANT == 50
    assert sb_stats.RESULTS_MIN_CONVERSIONS_PER_VARIANT == 5
    assert sb_stats.SRM_MIN_TOTAL_IDENTITIES == 100

    # Below threshold -> None via infer_treatment
    c_low = sb_stats.VariantStats(n=49, sum=20.0, sum_squares=20.0)
    t_ok = sb_stats.VariantStats(n=60, sum=25.0, sum_squares=25.0)
    assert sb_stats.infer_treatment(aggregation="occurrence", direction="up", control=c_low, treatment=t_ok) is None

    c_few_conv = sb_stats.VariantStats(n=60, sum=4.0, sum_squares=4.0)
    assert sb_stats.infer_treatment(aggregation="occurrence", direction="up", control=c_few_conv, treatment=t_ok) is None

    # Canonical mirage case parity check (259/81 vs 243/85 -> 79.7% win prob, 95% CI crosses 0)
    c_mirage = sb_stats.VariantStats(n=259, sum=81.0, sum_squares=81.0)
    t_mirage = sb_stats.VariantStats(n=243, sum=85.0, sum_squares=85.0)
    direct_mirage = sb_stats.compare_to_control(c_mirage, t_mirage)
    got_mirage = sb_stats.infer_treatment(aggregation="occurrence", direction="up", control=c_mirage, treatment=t_mirage)
    ref_mirage = _reference_compare_to_control(259, 81.0, 81.0, 243, 85.0, 85.0, direction="up")
    assert direct_mirage is not None and got_mirage is not None and ref_mirage is not None
    assert math.isclose(direct_mirage.lift, ref_mirage["lift"], rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(got_mirage.lift, ref_mirage["lift"], rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(got_mirage.ci_low, ref_mirage["ci_low"], rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(got_mirage.ci_high, ref_mirage["ci_high"], rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(got_mirage.chance_to_win, ref_mirage["chance_to_win"], rel_tol=1e-9, abs_tol=1e-9)
    assert got_mirage.ci_low < 0 < got_mirage.ci_high
    assert 0.78 < got_mirage.chance_to_win < 0.82

    # Guardrail direction="down" parity check
    c_guard = sb_stats.VariantStats(n=400, sum=32.0, sum_squares=32.0)
    t_guard = sb_stats.VariantStats(n=405, sum=89.0, sum_squares=89.0)
    got_guard = sb_stats.infer_treatment(aggregation="occurrence", direction="down", control=c_guard, treatment=t_guard)
    ref_guard = _reference_compare_to_control(400, 32.0, 32.0, 405, 89.0, 89.0, direction="down")
    assert got_guard is not None and ref_guard is not None
    assert math.isclose(got_guard.chance_to_win, ref_guard["chance_to_win"], rel_tol=1e-9, abs_tol=1e-9)
    assert got_guard.ci_low > 0
    assert got_guard.chance_to_win < 0.05

    # SRM p-value parity check
    assert sb_stats.srm_p_value([45], [1.0]) is None
    p_bal = sb_stats.srm_p_value([400, 405], [0.5, 0.5])
    ref_bal = _reference_srm_p_value_two_arm(400, 405)
    assert p_bal is not None and ref_bal is not None
    assert math.isclose(p_bal, ref_bal, rel_tol=1e-6, abs_tol=1e-6)
    assert p_bal >= 0.001

    p_skew = sb_stats.srm_p_value([700, 100], [0.5, 0.5])
    assert p_skew is not None and p_skew < 0.001


def test_sandbox_deterministic_bucketing_dedup_and_quarantine() -> None:
    proc, _port, base_url = start_sandbox_server(preseed=True, no_rate_limit=True)
    try:
        headers_sdk = {"X-Environment-Key": SANDBOX_CLIENT_KEY}
        headers_admin = {"Authorization": f"Api-Key {SANDBOX_ADMIN_TOKEN}"}

        # 1. Deterministic SHA-256 identity bucketing & ~50/50 split
        seen_variants: dict[str, int] = {"control": 0, "preloaded_starter": 0}
        for idx in range(200):
            ident = f"vis_bucket_{idx}"
            r1 = httpx.get(f"{base_url}/api/v1/identities/", params={"identifier": ident}, headers=headers_sdk, timeout=5)
            r2 = httpx.get(f"{base_url}/api/v1/identities/", params={"identifier": ident}, headers=headers_sdk, timeout=5)
            assert r1.status_code == 200 and r2.status_code == 200
            f1 = next(f for f in r1.json()["flags"] if f["feature"]["name"] == "workspace_onboarding_mode")
            f2 = next(f for f in r2.json()["flags"] if f["feature"]["name"] == "workspace_onboarding_mode")
            assert f1["variant"] == f2["variant"]
            assert f1["feature_state_value"] == f2["feature_state_value"]
            assert f1["metadata"]["experiment"]["in_experiment"] is True
            seen_variants[f1["variant"]] = seen_variants.get(f1["variant"], 0) + 1

        assert seen_variants["control"] > 70 and seen_variants["preloaded_starter"] > 70

        # 2. Event deduplication & multi-variant quarantine
        # Use the seed-scenario endpoint which reliably places events in the window,
        # then inject additional dedup/quarantine events on top.
        exp_id = 1

        # Reset and re-seed to get a clean experiment with known start time (15 min ago)
        reset_resp = httpx.post(f"{base_url}/_sandbox/seed-scenario", json={"scenario": "aa"}, headers=headers_admin, timeout=10)
        assert reset_resp.status_code == 200
        seed_data = reset_resp.json()
        # Verify seed worked – aa has control + preloaded_starter variants
        assert "results" in seed_data
        seed_metrics = seed_data["results"]["payload"]["metrics"]
        assert len(seed_metrics) > 0
        # Both variants should exist in the seeded results
        seed_primary = seed_metrics[0]
        assert "control" in seed_primary["variants"]
        assert "preloaded_starter" in seed_primary["variants"]

        # Record pre-injection counts
        pre_ctrl_n = seed_primary["variants"]["control"]["n"]
        pre_trt_n = seed_primary["variants"]["preloaded_starter"]["n"]

        # Inject dedup, quarantine, and unexposed events
        # Use timestamps 5 seconds in the past (well within the 15-min window)
        now_ms = int(time.time() * 1000) - 5000
        events_payload = {
            "events": [
                # Duplicate exposure for same user -> counts as 1
                {
                    "event": "$flag_exposure",
                    "feature_name": "workspace_onboarding_mode",
                    "identifier": "vis_dedup_user",
                    "value": "preloaded_starter",
                    "metadata": {"experiment_id": exp_id},
                    "timestamp": now_ms,
                },
                {
                    "event": "$flag_exposure",
                    "feature_name": "workspace_onboarding_mode",
                    "identifier": "vis_dedup_user",
                    "value": "preloaded_starter",
                    "metadata": {"experiment_id": exp_id},
                    "timestamp": now_ms + 1,
                },
                {
                    "event": "first_run_completed",
                    "feature_name": None,
                    "identifier": "vis_dedup_user",
                    "value": "1",
                    "timestamp": now_ms + 2,
                },
                # Contaminated user exposed to BOTH control and preloaded_starter -> quarantined
                {
                    "event": "$flag_exposure",
                    "feature_name": "workspace_onboarding_mode",
                    "identifier": "vis_dirty_user",
                    "value": "control",
                    "metadata": {"experiment_id": exp_id},
                    "timestamp": now_ms,
                },
                {
                    "event": "$flag_exposure",
                    "feature_name": "workspace_onboarding_mode",
                    "identifier": "vis_dirty_user",
                    "value": "preloaded_starter",
                    "metadata": {"experiment_id": exp_id},
                    "timestamp": now_ms + 1,
                },
                {
                    "event": "first_run_completed",
                    "feature_name": None,
                    "identifier": "vis_dirty_user",
                    "value": "1",
                    "timestamp": now_ms + 2,
                },
                # Unexposed user conversion -> ignored (no exposure event)
                {
                    "event": "first_run_completed",
                    "feature_name": None,
                    "identifier": "vis_unexposed_user",
                    "value": "1",
                    "timestamp": now_ms + 2,
                },
            ]
        }
        ev_resp = httpx.post(f"{base_url}/api/v1/events", json=events_payload, headers=headers_sdk, timeout=5)
        assert ev_resp.status_code == 202

        # Refresh results to include our new events
        ref_resp = httpx.post(
            f"{base_url}/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/{exp_id}/results/refresh/",
            headers=headers_admin,
            timeout=5,
        )
        assert ref_resp.status_code in {200, 202}
        res_resp = httpx.get(
            f"{base_url}/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/{exp_id}/results/",
            headers=headers_admin,
            timeout=5,
        )
        assert res_resp.status_code == 200
        result_payload = res_resp.json()["results"]["payload"]
        metrics = result_payload["metrics"]
        primary = metrics[0]

        # Verify both variants present
        assert "control" in primary["variants"], f"Missing 'control' in {list(primary['variants'].keys())}"
        assert "preloaded_starter" in primary["variants"], f"Missing 'preloaded_starter' in {list(primary['variants'].keys())}"

        # vis_dedup_user: 2 exposures deduped to 1, should add +1 to preloaded_starter count
        assert primary["variants"]["preloaded_starter"]["n"] == pre_trt_n + 1
        # vis_dirty_user: quarantined (both variants) -> excluded, control stays same
        assert primary["variants"]["control"]["n"] == pre_ctrl_n

        # Refresh exposures separately to verify quarantine exclusion
        expo_ref = httpx.post(
            f"{base_url}/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/{exp_id}/exposures/refresh",
            headers=headers_admin,
            timeout=5,
        )
        assert expo_ref.status_code in {200, 202}
        exposures_resp = httpx.get(
            f"{base_url}/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/{exp_id}/exposures/",
            headers=headers_admin,
            timeout=5,
        )
        if exposures_resp.status_code == 200:
            expo_payload = exposures_resp.json().get("exposures", {}).get("payload", {})
            assert expo_payload.get("excluded_identities", 0) >= 1
    finally:
        stop_process(proc)


def test_sandbox_refresh_rate_limit_429() -> None:
    proc, _port, base_url = start_sandbox_server(preseed=True, no_rate_limit=False)
    try:
        headers_admin = {"Authorization": f"Api-Key {SANDBOX_ADMIN_TOKEN}"}
        url = f"{base_url}/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/1/results/refresh/"
        r1 = httpx.post(url, headers=headers_admin, timeout=5)
        assert r1.status_code in {200, 202}
        r2 = httpx.post(url, headers=headers_admin, timeout=5)
        assert r2.status_code == 429
        assert "Retry-After" in r2.headers
    finally:
        stop_process(proc)


def test_oss_compose_ci_and_provisioner_contracts(tmp_path: Path) -> None:
    compose = (REPO_ROOT / "deploy" / "docker-compose.oss.yml").read_text(encoding="utf-8")
    assert "flagsmith/flagsmith:2.295.2" in compose
    assert "postgres:15-alpine" in compose
    assert "EXPERIMENTATION_ENABLED" in compose
    assert "USE_POSTGRES_FOR_ANALYTICS" in compose
    assert "healthcheck:" in compose

    ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "pull_request" in ci_yml
    assert "tests/test_contracts.py" in ci_yml
    assert "skills-ref" in ci_yml

    gate_yml = (REPO_ROOT / ".github" / "workflows" / "statguard-gate.example.yml").read_text(encoding="utf-8")
    assert "has_config" in gate_yml
    assert "IS_FORK_PR" in gate_yml

    # Verify provision_flagsmith mode precedence and non-dotted OSS Api-Key handling
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "provision_flagsmith",
        REPO_ROOT / "scripts" / "setup" / "provision_flagsmith.py",
    )
    assert spec is not None and spec.loader is not None
    pf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pf)

    (tmp_path / ".env").write_text("STATGUARD_MODE=cloud\nFLAGSMITH_API_KEY=abc.def\n", encoding="utf-8")
    (tmp_path / ".env.sandbox").write_text("STATGUARD_MODE=sandbox\n", encoding="utf-8")
    mode, env_path = pf.resolve_mode_and_env_file(None, None, repo_root=tmp_path)
    assert mode == "cloud" and env_path == tmp_path / ".env"

    assert pf.resolve_auth_header_scheme("oss_nondot_key", auth_scheme="auto", source_var="FLAGSMITH_API_KEY", mode="oss") == "Api-Key"
    cli_client = pf.FlagsmithCLIClient(
        flagsmith_bin="/bin/true",
        admin_url="http://127.0.0.1:8000",
        env_key="env1",
        api_key="oss_nondot_key",
        auth_scheme="auto",
        mode="oss",
    )
    assert cli_client.http_scheme == "Api-Key"
    assert cli_client.force_direct_http is True

    # Ensure record_demo.py and proof/demo/subtitles.srt have no drifted v1 mirage, stale token, or old brand literals
    record_demo_src = (REPO_ROOT / "tests" / "record_demo.py").read_text(encoding="utf-8")
    subtitles_src = (PROOF_DIR / "demo" / "subtitles.srt").read_text(encoding="utf-8")
    for stale in ("84% chance to win", "[-14.1%, +44.0%]", "+14.9% lift", "971 payload tokens", "971 tokens", "36.2%", "Workspace Sandbox"):
        assert stale not in record_demo_src, f"Drifted literal found in tests/record_demo.py: {stale}"
        assert stale not in subtitles_src, f"Drifted literal found in proof/demo/subtitles.srt: {stale}"
