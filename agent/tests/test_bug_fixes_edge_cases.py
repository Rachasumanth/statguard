"""Regression unit tests covering every edge case and bug fix across agent/ and sandbox/."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Thread

import httpx
import pytest

from statguard_agent.cli import main as cli_main
from statguard_agent.client import FlagsmithClient, StatGuardApiError, load_config
from statguard_agent.gatekeeper import evaluate_experiment_payload, run_doctor
from statguard_agent.janitor import (
    JanitorError,
    apply_dead_code_cleanup,
    create_cleanup_branch_and_pr,
    plan_dead_code_cleanup,
    scan_dead_code,
    verify_plan_clears_references,
)
from statguard_agent.mcp_server import StatGuardMCPServer
from statguard_agent.models import EXIT_OK, EvaluationReport, Verdict
from statguard_agent.security import (
    SecurityError,
    confirm_challenge_cli,
    create_challenge,
    get_challenge,
    save_prewrite_snapshot,
    verify_and_consume_approval,
)
from statguard_agent.stats import (
    VariantStats,
    chi_squared_survival,
    compare_to_control,
    estimate_additional_sessions_per_arm,
    srm_p_value,
    wilson_hilferty_p_value,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sandbox import stats as sb_stats  # noqa: E402
from sandbox.server import SandboxHTTPServer  # noqa: E402
from sandbox.store import SandboxStore  # noqa: E402


class _FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_stats_and_sandbox_nan_inf_zero_and_equal_rate_bounds() -> None:
    # 1. sandbox.stats.VariantStats.mean must not ZeroDivisionError when n == 0
    empty_sb = sb_stats.VariantStats(n=0, sum=0.0, sum_squares=0.0)
    assert empty_sb.mean == 0.0
    assert empty_sb.variance == 0.0

    # 2. n < 2, zero baseline, NaN, and Inf never crash or return non-finite results
    assert compare_to_control(VariantStats(n=1, sum=1.0), VariantStats(n=50, sum=20.0)) is None
    assert compare_to_control(VariantStats(n=50, sum=0.0), VariantStats(n=50, sum=20.0)) is None
    assert compare_to_control(VariantStats(n=50, sum=float("nan")), VariantStats(n=50, sum=20.0)) is None
    assert compare_to_control(VariantStats(n=50, sum=20.0), VariantStats(n=50, sum=float("inf"))) is None
    assert sb_stats.compare_to_control(
        sb_stats.VariantStats(n=50, sum=float("nan"), sum_squares=10.0),
        sb_stats.VariantStats(n=50, sum=20.0, sum_squares=20.0),
    ) is None

    # 3. Equal 100% rates (zero variance) and 0% treatment vs >0% control work cleanly
    both_full = compare_to_control(
        VariantStats(n=60, sum=60.0, sum_squares=60.0),
        VariantStats(n=60, sum=60.0, sum_squares=60.0),
    )
    assert both_full is not None
    assert both_full.lift == 0.0
    assert both_full.crosses_zero is True
    assert both_full.chance_to_win == 0.5

    zero_trt_guard = compare_to_control(
        VariantStats(n=60, sum=15.0, sum_squares=15.0),
        VariantStats(n=60, sum=0.0, sum_squares=0.0),
        direction="down",
    )
    assert zero_trt_guard is not None
    assert zero_trt_guard.lift == -1.0
    assert zero_trt_guard.chance_to_win == 1.0

    # 4. SRM & chi-squared guard NaN/Inf/negative inputs
    assert srm_p_value([-5, 105], [0.5, 0.5]) is None
    assert srm_p_value([50, 50], [float("nan"), 0.5]) is None
    assert srm_p_value([50, 50], [float("inf"), 0.5]) is None
    assert sb_stats.srm_p_value([-1, 100], [0.5, 0.5]) is None
    assert chi_squared_survival(float("nan"), 2) == 1.0
    assert chi_squared_survival(float("inf"), 2) == 0.0
    assert wilson_hilferty_p_value(float("nan"), 10) == 1.0
    assert wilson_hilferty_p_value(float("inf"), 10) == 0.0

    # 5. Additional sessions estimator handles NaN, Inf, and boundary min_chance_to_win
    assert estimate_additional_sessions_per_arm(
        control_n=100, control_rate=0.3, variant_n=100, variant_rate=0.4,
        lift=float("nan"), ci_low=-0.1, ci_high=0.5, chance_to_win=0.8,
    ) is None
    assert estimate_additional_sessions_per_arm(
        control_n=100, control_rate=0.3, variant_n=100, variant_rate=0.4,
        lift=0.3, ci_low=-0.1, ci_high=0.7, chance_to_win=0.8, min_chance_to_win=1.0,
    ) is None
    assert sb_stats.estimate_additional_sessions_per_arm(
        control_n=100, control_rate=0.3, variant_n=100, variant_rate=0.4,
        lift=float("inf"), ci_low=-0.1, ci_high=0.5, chance_to_win=0.8,
    ) is None


def test_security_concurrent_challenge_consumption_and_same_second_snapshots(tmp_path: Path) -> None:
    state_dir = tmp_path / ".statguard"
    chg = create_challenge(
        experiment_id=1,
        feature_name="workspace_onboarding_mode",
        winning_variant="preloaded_starter",
        winning_variant_id=21,
        state_dir=state_dir,
    )
    confirm_challenge_cli(
        chg.challenge_id,
        state_dir=state_dir,
        input_stream=_FakeTTY("APPROVE\n"),
        output_stream=io.StringIO(),
    )

    # Concurrent threads attempting to consume the same single-use challenge:
    # file/process lock must allow exactly 1 winner and reject all others as ALREADY_CONSUMED.
    def try_consume(_: int) -> str:
        try:
            verify_and_consume_approval(
                chg.challenge_id,
                1,
                "preloaded_starter",
                state_dir=state_dir,
            )
            return "CONSUMED"
        except SecurityError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(try_consume, range(8)))

    assert outcomes.count("CONSUMED") == 1
    assert outcomes.count("CHALLENGE_ALREADY_CONSUMED") == 7

    # Concurrent same-second snapshots must produce distinct valid JSON files
    def make_snap(idx: int) -> Path:
        receipt = save_prewrite_snapshot(
            experiment_id=1,
            feature_name="workspace_onboarding_mode",
            admin_api_url="http://127.0.0.1:8000",
            env_key="fs_sandbox_client_key",
            project_id=1,
            feature_id=10,
            experiment={"id": 1, "call": idx},
            state_dir=state_dir,
        )
        return Path(receipt.snapshot_path)

    with ThreadPoolExecutor(max_workers=6) as pool:
        snap_paths = list(pool.map(make_snap, range(6)))

    assert len({str(p) for p in snap_paths}) == 6
    for p in snap_paths:
        assert p.is_file()
        assert json.loads(p.read_text(encoding="utf-8"))["experiment_id"] == 1

    # Malformed challenge record raises SecurityError in get_challenge (not raw TypeError)
    approvals_file = state_dir / "pending_approvals.json"
    store = json.loads(approvals_file.read_text(encoding="utf-8"))
    store["challenges"]["chg_broken"] = {"unexpected_field": 123}
    approvals_file.write_text(json.dumps(store), encoding="utf-8")
    with pytest.raises(SecurityError) as bad_rec:
        get_challenge("chg_broken", state_dir=state_dir)
    assert bad_rec.value.code == "INVALID_APPROVAL_RECORD"


def test_load_config_reads_env_oss_and_invalid_json_raises_api_error(tmp_path: Path) -> None:
    # Even when .env has Cloud config, --mode oss must read .env.oss
    cloud_tok = "cloud_org." + "secret_123"
    oss_tok = "oss_nondotted_" + "token_999"
    (tmp_path / ".env").write_text(
        f"STATGUARD_MODE=cloud\nFLAGSMITH_ENVIRONMENT_KEY=cloud_env\nFLAGSMITH_API_KEY={cloud_tok}\n",
        encoding="utf-8",
    )
    (tmp_path / ".env.oss").write_text(
        "\n".join(
            [
                "STATGUARD_MODE=oss",
                "FLAGSMITH_ADMIN_API_URL=http://127.0.0.1:8100",
                "FLAGSMITH_ENVIRONMENT_KEY=oss_env_abc",
                f"FLAGSMITH_API_KEY={oss_tok}",
                "FLAGSMITH_EXPERIMENT_ID=7",
            ]
        ),
        encoding="utf-8",
    )
    cfg = load_config(mode="oss", repo_root=tmp_path, environ={})
    assert cfg.mode == "oss"
    assert cfg.admin_api_url == "http://127.0.0.1:8100"
    assert cfg.env_key == "oss_env_abc"
    assert cfg.api_key == oss_tok
    assert cfg.auth_scheme == "api-key"
    assert cfg.experiment_id == 7

    # Non-JSON 200 response raises StatGuardApiError with redacted secret
    def html_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=f"<html>Error leaking {oss_tok}</html>")

    with FlagsmithClient(cfg, transport=httpx.MockTransport(html_handler)) as client:
        with pytest.raises(StatGuardApiError) as api_exc:
            client.get_environment()
    assert oss_tok not in str(api_exc.value)
    assert "invalid JSON" in str(api_exc.value)


def test_gatekeeper_catches_one_sided_srm_nan_payloads_and_doctor_resilience(tmp_path: Path) -> None:
    # 1. One-sided SRM (120 control vs 0 treatment, so treatment key absent from variants dict)
    experiment = {
        "id": 1,
        "name": "One-Sided SRM",
        "status": "running",
        "feature": 10,
        "metrics": [{"metric": 1, "expected_direction": "increase"}],
        "experiment_rollout": {
            "rollout_percentage": 100,
            "multivariate_feature_state_values": [{"multivariate_feature_option": 21, "percentage_allocation": 50}],
        },
    }
    catalog = [{"id": 1, "name": "Goal", "aggregation": "occurrence", "direction": "up", "definition": {"event": "conv"}}]
    feature = {"id": 10, "name": "my_flag", "multivariate_options": [{"id": 21, "key": "trt", "string_value": "trt"}]}
    results = {
        "results": {
            "payload": {
                "srm_p_value": float("nan"),
                "metrics": [
                    {
                        "metric_id": 1,
                        "variants": {"control": {"n": 120, "sum": 30.0}},
                        "inference": {"trt": {"lift": float("nan"), "ci_low": 0.1, "ci_high": 0.5, "chance_to_win": 0.99}},
                    }
                ],
            }
        }
    }
    report = evaluate_experiment_payload(
        experiment=experiment,
        results_envelope=results,
        metrics_catalog=catalog,
        feature_detail=feature,
    )
    assert report.verdict == Verdict.BLOCKED_SRM
    assert report.srm_p_value is not None and report.srm_p_value < 0.001

    # 2. Doctor catches partial missing MV option key and degrades cleanly when /warehouse-connections/ returns 403
    cfg = load_config(mode="oss", repo_root=tmp_path, environ={
        "FLAGSMITH_ADMIN_API_URL": "http://localhost:8000",
        "FLAGSMITH_ENVIRONMENT_KEY": "oss_env",
        "FLAGSMITH_API_KEY": "oss_key",
    })

    def partial_key_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/api/v1/environments/oss_env/":
            return httpx.Response(200, json={"id": 1, "name": "OSS", "project": 1})
        if path == "/api/v1/environments/oss_env/experiments/1/":
            return httpx.Response(200, json={
                "id": 1, "name": "Exp", "feature": 10,
                "metrics": [{"metric": 1, "expected_direction": "increase"}],
                "experiment_rollout": {"rollout_percentage": 100, "multivariate_feature_state_values": [
                    {"multivariate_feature_option": 21, "percentage_allocation": 25},
                    {"multivariate_feature_option": 22, "percentage_allocation": 25},
                ]},
            })
        if path == "/api/v1/environments/oss_env/experiment-metrics/":
            return httpx.Response(200, json=[{"id": 1, "name": "Goal", "aggregation": "occurrence", "direction": "up"}])
        if path == "/api/v1/projects/1/features/10/":
            return httpx.Response(200, json={
                "id": 10, "name": "my_flag",
                "multivariate_options": [
                    {"id": 21, "key": "var_a", "string_value": "a"},
                    {"id": 22, "key": "", "string_value": "b"},
                ],
            })
        if path == "/api/v1/environments/oss_env/experiments/1/results/":
            return httpx.Response(200, json={"results": {"payload": {"metrics": []}}})
        if path == "/api/v1/flags/":
            return httpx.Response(200, json=[{"id": 1, "feature": {"id": 10, "name": "my_flag"}, "enabled": True}])
        if path == "/api/v1/environments/oss_env/warehouse-connections/":
            return httpx.Response(403, json={"detail": "Enterprise only"})
        return httpx.Response(404)

    with FlagsmithClient(cfg, transport=httpx.MockTransport(partial_key_handler)) as client:
        doc = run_doctor(client, experiment_id=1)

    checks = {c.name: c for c in doc.checks}
    assert checks["multivariate_options"].status == "fail"
    assert "1/2" in checks["multivariate_options"].message
    assert checks["warehouse_status"].status == "warn"
    assert doc.warehouse_mode == "oss_local_fallback_ready"


def test_janitor_spaced_paths_comments_crlf_and_selective_staging(tmp_path: Path) -> None:
    repo = tmp_path / "Toggle Wars" / "spaced repo"
    app_dir = repo / "web app"
    (app_dir / "src").mkdir(parents=True)

    # Create .statguard secret & snapshot WITHOUT .gitignore to ensure git add never sweeps them!
    snap_dir = repo / ".statguard" / "snapshots"
    snap_dir.mkdir(parents=True)
    (repo / ".statguard" / ".hmac_secret").write_text("secret123\n", encoding="utf-8")
    (snap_dir / "1-snap.json").write_text("{}\n", encoding="utf-8")

    # File with CRLF, judge comments inside select block, and /* ... */ wrapper comment
    (app_dir / "src" / "Main.tsx").write_bytes(
        (
            "// @statguard-flag-select-start: my_flag\r\n"
            "// WHY: routing comment inside select block must not crash Janitor\r\n"
            "// @statguard-flag-variant: active\r\n"
            "const v = useFlag('my_flag');\r\n"
            "// @statguard-flag-variant-end\r\n"
            "// @statguard-flag-variant: winner\r\n"
            "/*\r\n"
            "const v = 'winner';\r\n"
            "*/\r\n"
            "// @statguard-flag-variant-end\r\n"
            "// @statguard-flag-select-end: my_flag\r\n"
        ).encode("utf-8")
    )

    # File with >3 line JSDoc header above @statguard-flag-only-for marker
    (app_dir / "src" / "Loser.tsx").write_text(
        "\n".join(
            [
                "/**",
                " * Multi-line JSDoc header for judges.",
                " * Explains why loser component exists.",
                " * Line 4 pushes marker past line 3!",
                " */",
                "// @statguard-flag-only-for: loser",
                "export const Loser = () => null;",
                "",
            ]
        ),
        encoding="utf-8",
    )

    # Non-git dry-run works cleanly; non-dry-run raises JanitorError
    plan_nongit = plan_dead_code_cleanup(
        app_dir, "my_flag", "winner", known_variants={"winner", "loser"}, repo_root=repo
    )
    verify_plan_clears_references(plan_nongit)
    assert "src/Loser.tsx" in plan_nongit.deleted_files
    assert "\r\nconst v = 'winner';\r\n" in ("\r\n" + plan_nongit.modified_files["src/Main.tsx"])

    rep = EvaluationReport(
        experiment_id=1,
        feature_name="my_flag",
        verdict=Verdict.SHIP_READY,
        srm_p_value=0.8,
        winning_variant="winner",
        winning_variant_id=2,
        goal_metrics=[],
        guardrail_metrics=[],
        reasons=["ok"],
    )
    branch, sha, _url, payload = create_cleanup_branch_and_pr(
        repo_root=repo, report=rep, plan=plan_nongit, dry_run=True
    )
    assert branch == "chore/retire-my-flag"
    assert sha is None and payload["mode"] == "dry-run"
    with pytest.raises(JanitorError, match="rev-parse"):
        create_cleanup_branch_and_pr(repo_root=repo, report=rep, plan=plan_nongit, skip_pr=True, dry_run=False)

    # Now initialize git WITHOUT .gitignore and verify `.statguard/` is NOT staged/committed
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "add", "web app"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Test root == app_dir (`.`) so git_target would have been `.`
    plan_root = plan_dead_code_cleanup(
        repo, "my_flag", "winner", known_variants={"winner", "loser"}, repo_root=repo
    )
    assert apply_dead_code_cleanup(plan_root) == 0
    assert scan_dead_code("my_flag", repo).total_hits == 0

    _, commit_sha, _, _ = create_cleanup_branch_and_pr(
        repo_root=repo, report=rep, plan=plan_root, skip_pr=True, dry_run=False
    )
    committed = subprocess.run(
        ["git", "show", "--name-only", "--pretty=", commit_sha],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.splitlines()
    assert not any(".statguard" in f for f in committed)
    assert "web app/src/Main.tsx" in committed


def test_mcp_promote_avoids_duplicate_gets_and_sandbox_bad_params_return_400(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Reuse SandboxHTTPServer directly to verify HTTP 400 on malformed query/Content-Length & None rollout_pct
    store = SandboxStore(preseed_experiment=True, rate_limit_enabled=False)
    store.experiments[1].rollout["rollout_percentage"] = None
    ident = store.evaluate_identity("fs_sandbox_client_key", "vis_none_pct")
    assert ident["identifier"] == "vis_none_pct"

    sb_server = SandboxHTTPServer(("127.0.0.1", 0), store)
    t = Thread(target=sb_server.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{sb_server.server_port}"
        bad_query = httpx.get(
            f"{base}/api/v1/features/featurestates/?environment=abc&feature=1",
            headers={"Authorization": "Api-Key fs_sandbox_admin_token"},
        )
        assert bad_query.status_code == 400

        import socket

        with socket.create_connection(("127.0.0.1", sb_server.server_port), timeout=5.0) as sock:
            sock.sendall(b"POST /_sandbox/reset HTTP/1.1\r\nHost: localhost\r\nContent-Length: -5\r\nConnection: close\r\n\r\n")
            raw_resp = sock.recv(4096).decode("utf-8", errors="replace")
        assert raw_resp.startswith("HTTP/1.1 400 ")

        # Seed converged scenario and verify MCP promote_winner issues only 1 GET per resource
        seed_resp = httpx.post(f"{base}/_sandbox/seed-scenario", json={"scenario": "converged"})
        assert seed_resp.status_code == 200

        state_dir = tmp_path / ".statguard"
        monkeypatch.setenv("STATGUARD_MODE", "sandbox")
        monkeypatch.setenv("FLAGSMITH_ADMIN_API_URL", base)
        monkeypatch.setenv("FLAGSMITH_ENVIRONMENT_KEY", "fs_sandbox_client_key")
        monkeypatch.setenv(f"FLAGSMITH_API_KEY_127_0_0_1_{sb_server.server_port}", "fs_sandbox_admin_token")
        monkeypatch.setattr("statguard_agent.client.FlagsmithClient._discover_cli", staticmethod(lambda: None))

        # Test CLI FLAGSMITH_EXPERIMENT_ID fallback from .env.sandbox BEFORE archiving the flag
        (tmp_path / ".env.sandbox").write_text(
            f"STATGUARD_MODE=sandbox\nFLAGSMITH_ADMIN_API_URL={base}\n"
            "FLAGSMITH_ENVIRONMENT_KEY=fs_sandbox_client_key\n"
            f"FLAGSMITH_API_KEY_127_0_0_1_{sb_server.server_port}=fs_sandbox_admin_token\n"
            "FLAGSMITH_EXPERIMENT_ID=1\n",
            encoding="utf-8",
        )
        rc = cli_main(["doctor", "--repo-root", str(tmp_path), "--json"])
        assert rc == EXIT_OK

        mcp = StatGuardMCPServer(state_dir=state_dir)
        eval_msg = mcp.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "statguard_evaluate_gate", "arguments": {"experiment_id": 1, "repo_root": str(tmp_path)}},
        })
        assert eval_msg is not None
        cid = json.loads(eval_msg["result"]["content"][0]["text"])["challenge_id"]
        confirm_challenge_cli(cid, state_dir=state_dir, input_stream=_FakeTTY("APPROVE\n"), output_stream=io.StringIO())

        # Spy on FlagsmithClient.get_experiment during promote_winner to verify no duplicate GETs
        orig_get_exp = FlagsmithClient.get_experiment
        exp_get_calls: list[int] = []

        def tracked_get_exp(self: FlagsmithClient, exp_id: int, env_key: str | None = None):
            exp_get_calls.append(exp_id)
            return orig_get_exp(self, exp_id, env_key)

        monkeypatch.setattr(FlagsmithClient, "get_experiment", tracked_get_exp)

        promo_msg = mcp.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "statguard_promote_winner", "arguments": {
                "experiment_id": 1, "challenge_id": cid, "repo_root": str(tmp_path),
            }},
        })
        assert promo_msg is not None
        promo_data = json.loads(promo_msg["result"]["content"][0]["text"])
        assert promo_data["promoted"] is True
        assert exp_get_calls == [1]
        assert Path(promo_data["snapshot_path"]).is_file()
    finally:
        sb_server.shutdown()
        sb_server.server_close()
