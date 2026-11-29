"""Tests for interactive human approval gate and CLI `evaluate`, `doctor`, `confirm`, `ship`, and `scan-dead-code`."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

from statguard_agent.approval import APPROVAL_PROMPT, prompt_for_approval
from statguard_agent.cli import main
from statguard_agent.models import EXIT_ABORTED, EXIT_BLOCKED, EXIT_ERROR, EXIT_OK
from statguard_agent.security import create_challenge, get_challenge


class _FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_prompt_for_approval_exact_match_and_rejections() -> None:
    out = io.StringIO()
    assert prompt_for_approval(input_stream=io.StringIO("APPROVE\n"), output_stream=out) is True
    assert APPROVAL_PROMPT in out.getvalue()

    for bad_input in ("approve\n", "APPROVE \n", "yes\n", "\n", ""):
        assert prompt_for_approval(input_stream=io.StringIO(bad_input), output_stream=io.StringIO()) is False


def _start_mock_flagsmith_server(
    scenario: str,
    *,
    env_name: str = "Development",
) -> tuple[HTTPServer, list[tuple[str, str, Any]]]:
    mutations: list[tuple[str, str, Any]] = []

    if scenario == "mirage":
        goal_c = {"n": 259, "sum": 81.0, "sum_squares": 81.0}
        goal_v = {"n": 243, "sum": 85.0, "sum_squares": 85.0}
        goal_inf = {"lift": 0.118478, "ci_low": -0.160529, "ci_high": 0.397485, "chance_to_win": 0.797375}
        guard_c = {"n": 259, "sum": 23.0, "sum_squares": 23.0}
        guard_v = {"n": 243, "sum": 13.0, "sum_squares": 13.0}
        guard_inf = {"lift": -0.397567, "ci_low": -0.794269, "ci_high": -0.000864, "chance_to_win": 0.975249}
    else:
        goal_c = {"n": 400, "sum": 120.0, "sum_squares": 120.0}
        goal_v = {"n": 405, "sum": 182.0, "sum_squares": 182.0}
        goal_inf = {"lift": 0.4979, "ci_low": 0.2286, "ci_high": 0.7673, "chance_to_win": 0.9998}
        guard_c = {"n": 400, "sum": 32.0, "sum_squares": 32.0}
        guard_v = {"n": 405, "sum": 31.0, "sum_squares": 31.0}
        guard_inf = {"lift": -0.0432, "ci_low": -0.491, "ci_high": 0.404, "chance_to_win": 0.575}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path = self.path.split("?")[0]
            if path == "/api/v1/environments/fs_sandbox_client_key/":
                self._send(200, {"id": 1, "name": env_name, "project": 1, "api_key": "fs_sandbox_client_key"})
            elif path == "/api/v1/environments/fs_sandbox_client_key/experiments/1/":
                self._send(
                    200,
                    {
                        "id": 1,
                        "name": "Workspace Onboarding Mode Test",
                        "hypothesis": "Preloaded starter lifts first_run_completed",
                        "status": "running",
                        "feature": 10,
                        "metrics": [
                            {"metric": 1, "expected_direction": "increase"},
                            {"metric": 2, "expected_direction": "not_increase"},
                        ],
                        "experiment_rollout": {
                            "rollout_percentage": 100,
                            "feature_state_value": {"type": "string", "value": "blank_canvas"},
                            "multivariate_feature_state_values": [
                                {"multivariate_feature_option": 21, "percentage_allocation": 50}
                            ],
                        },
                    },
                )
            elif path == "/api/v1/environments/fs_sandbox_client_key/experiment-metrics/":
                self._send(
                    200,
                    [
                        {
                            "id": 1,
                            "name": "First Run Completed",
                            "aggregation": "occurrence",
                            "direction": "up",
                            "definition": {"version": 1, "event": "first_run_completed"},
                        },
                        {
                            "id": 2,
                            "name": "Session Reset or Error",
                            "aggregation": "occurrence",
                            "direction": "down",
                            "definition": {"version": 1, "event": "session_reset_or_error"},
                        },
                    ],
                )
            elif path == "/api/v1/environments/fs_sandbox_client_key/warehouse-connections/":
                self._send(200, [{"id": 1, "warehouse_type": "flagsmith", "status": "connected"}])
            elif path == "/api/v1/flags/":
                self._send(
                    200,
                    [
                        {
                            "id": 1,
                            "feature": {"id": 10, "name": "workspace_onboarding_mode", "type": "MULTIVARIATE"},
                            "enabled": True,
                            "feature_state_value": "blank_canvas",
                        }
                    ],
                )
            elif path == "/api/v1/features/featurestates/":
                self._send(
                    200,
                    {
                        "results": [
                            {
                                "id": 10,
                                "enabled": True,
                                "feature_state_value": {"type": "unicode", "string_value": "blank_canvas"},
                                "multivariate_feature_state_values": [
                                    {"multivariate_feature_option": 21, "percentage_allocation": 50}
                                ],
                            }
                        ]
                    },
                )
            elif path == "/api/v1/projects/1/features/10/":
                self._send(
                    200,
                    {
                        "id": 10,
                        "name": "workspace_onboarding_mode",
                        "default_enabled": True,
                        "initial_value": "blank_canvas",
                        "is_archived": False,
                        "multivariate_options": [
                            {"id": 21, "string_value": "preloaded_starter", "key": "preloaded_starter"}
                        ],
                    },
                )
            elif path == "/api/v1/environments/fs_sandbox_client_key/experiments/1/results/":
                self._send(
                    200,
                    {
                        "results": {
                            "as_of": "2026-11-28T20:00:00Z",
                            "payload": {
                                "srm_p_value": 0.475156 if scenario == "mirage" else 0.78,
                                "metrics": [
                                    {
                                        "metric_id": 1,
                                        "variants": {"control": goal_c, "preloaded_starter": goal_v},
                                        "inference": {"preloaded_starter": goal_inf},
                                    },
                                    {
                                        "metric_id": 2,
                                        "variants": {"control": guard_c, "preloaded_starter": guard_v},
                                        "inference": {"preloaded_starter": guard_inf},
                                    },
                                ],
                            },
                        }
                    },
                )
            else:
                self._send(404, {"detail": f"not found: {self.path}"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path.endswith("/results/refresh/"):
                self._send(429, {"detail": "Rate limited"})
            elif self.path.endswith("/complete/"):
                mutations.append(("POST", self.path, body))
                self._send(200, {"status": "completed", **body})
            else:
                self._send(404, {"detail": "not found"})

        def do_PATCH(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            mutations.append(("PATCH", self.path, body))
            self._send(200, {"id": 10, **body})

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, mutations


def _init_temp_git_repo(root: Path, app_subdir: str = "app") -> Path:
    app_dir = root / app_subdir
    (app_dir / "src").mkdir(parents=True)
    (app_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "fixture-app",
                "version": "1.0.0",
                "scripts": {
                    "build": "node -e \"process.exit(0)\"",
                    "test": "node -e \"process.exit(0)\"",
                },
            }
        ),
        encoding="utf-8",
    )
    (app_dir / "src/Workspace.tsx").write_text(
        "\n".join(
            [
                "// @statguard-flag-select-start: workspace_onboarding_mode",
                "// @statguard-flag-variant: active",
                "const mode = useExperiment('workspace_onboarding_mode').value;",
                "// @statguard-flag-variant-end",
                "// @statguard-flag-variant: preloaded_starter",
                "// const mode = 'preloaded_starter';",
                "// @statguard-flag-variant-end",
                "// @statguard-flag-variant: blank_canvas",
                "// const mode = 'blank_canvas';",
                "// @statguard-flag-variant-end",
                "// @statguard-flag-select-end: workspace_onboarding_mode",
                "export default mode;",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (app_dir / "src/Blank.tsx").write_text(
        "// @statguard-flag-only-for: blank_canvas\nexport const B = 1;\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "StatGuard Test"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
    return root


def test_cli_evaluate_exit_codes_and_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server, _ = _start_mock_flagsmith_server("mirage")
    try:
        monkeypatch.setenv("STATGUARD_MODE", "sandbox")
        monkeypatch.setenv("FLAGSMITH_ADMIN_API_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("FLAGSMITH_ENVIRONMENT_KEY", "fs_sandbox_client_key")
        monkeypatch.setenv("FLAGSMITH_API_KEY_127_0_0_1_" + str(server.server_port), "fs_sandbox_admin_token")

        rc = main(["evaluate", "--experiment-id", "1", "--repo-root", str(tmp_path), "--json"])
        assert rc == EXIT_BLOCKED
        payload = json.loads(capsys.readouterr().out)
        assert payload["verdict"] == "BLOCKED_INCONCLUSIVE"
        assert payload["goal_metrics"][0]["additional_sessions_needed_per_arm"] == 1141
    finally:
        server.shutdown()


def test_cli_doctor_json_and_confirm_tty_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server, _ = _start_mock_flagsmith_server("converged")
    try:
        monkeypatch.setenv("STATGUARD_MODE", "sandbox")
        monkeypatch.setenv("FLAGSMITH_ADMIN_API_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("FLAGSMITH_ENVIRONMENT_KEY", "fs_sandbox_client_key")

        rc_doc = main(["doctor", "--experiment-id", "1", "--repo-root", str(tmp_path), "--json"])
        assert rc_doc == EXIT_OK
        doc_payload = json.loads(capsys.readouterr().out)
        assert doc_payload["healthy"] is True
        assert doc_payload["status"] in ("PASS", "WARN")
        assert len(doc_payload["checks"]) == 7

        chg = create_challenge(
            experiment_id=1,
            feature_name="workspace_onboarding_mode",
            winning_variant="preloaded_starter",
            winning_variant_id=21,
            repo_root=tmp_path,
        )

        # Non-TTY stdin must be refused so agents cannot pipe APPROVE
        monkeypatch.setattr("sys.stdin", io.StringIO("APPROVE\n"))
        rc_nontty = main(["confirm", chg.challenge_id, "--repo-root", str(tmp_path)])
        assert rc_nontty == EXIT_ERROR
        assert get_challenge(chg.challenge_id, repo_root=tmp_path).status == "pending"
        capsys.readouterr()

        # Real TTY APPROVE confirms cleanly
        monkeypatch.setattr("sys.stdin", _FakeTTY("APPROVE\n"))
        rc_tty = main(["confirm", chg.challenge_id, "--repo-root", str(tmp_path), "--json"])
        assert rc_tty == EXIT_OK
        confirm_out = json.loads(capsys.readouterr().out)
        assert confirm_out["confirmed"] is True
        assert confirm_out["status"] == "confirmed"
    finally:
        server.shutdown()


def test_cli_ship_blocks_without_prompt_when_inconclusive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, mutations = _start_mock_flagsmith_server("mirage")
    repo = _init_temp_git_repo(tmp_path)
    try:
        monkeypatch.setenv("STATGUARD_MODE", "sandbox")
        monkeypatch.setenv("FLAGSMITH_ADMIN_API_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("FLAGSMITH_ENVIRONMENT_KEY", "fs_sandbox_client_key")

        rc = main(["ship", "--experiment-id", "1", "--repo-root", str(repo), "--skip-pr", "--json"])
        assert rc == EXIT_BLOCKED
        assert mutations == []
        assert (repo / "app/src/Blank.tsx").exists()
    finally:
        server.shutdown()


def test_cli_ship_prod_guard_blocks_without_allow_prod(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, mutations = _start_mock_flagsmith_server("converged", env_name="Production")
    repo = _init_temp_git_repo(tmp_path)
    try:
        monkeypatch.setenv("STATGUARD_MODE", "sandbox")
        monkeypatch.setenv("FLAGSMITH_ADMIN_API_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("FLAGSMITH_ENVIRONMENT_KEY", "fs_sandbox_client_key")
        monkeypatch.delenv("STATGUARD_ALLOW_PROD", raising=False)

        monkeypatch.setattr("sys.stdin", io.StringIO("APPROVE\n"))
        rc_blocked = main(["ship", "--experiment-id", "1", "--repo-root", str(repo), "--skip-pr"])
        assert rc_blocked == EXIT_ERROR
        assert mutations == []

        # --allow-prod permits shipping cleanly
        monkeypatch.setattr("statguard_agent.client.FlagsmithClient._discover_cli", staticmethod(lambda: None))
        monkeypatch.setattr("sys.stdin", io.StringIO("APPROVE\n"))
        rc_ok = main(["ship", "--experiment-id", "1", "--repo-root", str(repo), "--allow-prod", "--skip-pr", "--json"])
        assert rc_ok == EXIT_OK
        assert len(mutations) == 2
    finally:
        server.shutdown()


def test_cli_ship_abort_on_non_approve_and_eof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, mutations = _start_mock_flagsmith_server("converged")
    repo = _init_temp_git_repo(tmp_path)
    try:
        monkeypatch.setenv("STATGUARD_MODE", "sandbox")
        monkeypatch.setenv("FLAGSMITH_ADMIN_API_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("FLAGSMITH_ENVIRONMENT_KEY", "fs_sandbox_client_key")

        monkeypatch.setattr("sys.stdin", io.StringIO("approve\n"))
        rc1 = main(["ship", "--experiment-id", "1", "--repo-root", str(repo), "--skip-pr"])
        assert rc1 == EXIT_ABORTED
        assert mutations == []
        assert (repo / "app/src/Blank.tsx").exists()

        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        rc2 = main(["ship", "--experiment-id", "1", "--repo-root", str(repo), "--skip-pr"])
        assert rc2 == EXIT_ABORTED
        assert mutations == []
    finally:
        server.shutdown()


def test_cli_ship_dry_run_on_approve_leaves_repo_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server, mutations = _start_mock_flagsmith_server("converged")
    repo = _init_temp_git_repo(tmp_path)
    try:
        monkeypatch.setenv("STATGUARD_MODE", "sandbox")
        monkeypatch.setenv("FLAGSMITH_ADMIN_API_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("FLAGSMITH_ENVIRONMENT_KEY", "fs_sandbox_client_key")
        monkeypatch.setattr("sys.stdin", io.StringIO("APPROVE\n"))

        rc = main(["ship", "--experiment-id", "1", "--repo-root", str(repo), "--dry-run", "--json"])
        assert rc == EXIT_OK
        out = json.loads(capsys.readouterr().out)
        assert out["approved"] is True
        assert out["dry_run"] is True
        assert out["pr_payload"]["mode"] == "dry-run"
        assert mutations == []
        assert (repo / "app/src/Blank.tsx").exists()
    finally:
        server.shutdown()


def test_cli_ship_approve_skip_pr_with_custom_app_dir_and_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server, mutations = _start_mock_flagsmith_server("converged")
    repo = _init_temp_git_repo(tmp_path, app_subdir="packages/web")
    try:
        monkeypatch.setenv("STATGUARD_MODE", "sandbox")
        monkeypatch.setenv("FLAGSMITH_ADMIN_API_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("FLAGSMITH_ENVIRONMENT_KEY", "fs_sandbox_client_key")
        monkeypatch.setattr("statguard_agent.client.FlagsmithClient._discover_cli", staticmethod(lambda: None))
        monkeypatch.setattr("sys.stdin", io.StringIO("APPROVE\n"))

        rc = main(
            [
                "ship",
                "--experiment-id",
                "1",
                "--repo-root",
                str(repo),
                "--app-dir",
                "packages/web",
                "--skip-pr",
                "--json",
            ]
        )
        assert rc == EXIT_OK

        out = json.loads(capsys.readouterr().out)
        assert out["completed_experiment"] is True
        assert out["archived_feature"] is True
        assert out["archive_method"] == "rest_fallback"
        assert out["remaining_references"] == 0
        assert out["build_passed"] is True
        assert out["tests_passed"] is True
        assert out["branch_name"] == "chore/retire-workspace-onboarding-mode"
        assert out["pr_payload"]["mode"] == "skip-pr"
        assert "rg workspace_onboarding_mode packages/web/" in out["pr_payload"]["body"]
        assert Path(out["snapshot_path"]).is_file()
        assert "flagsmith feature update workspace_onboarding_mode --unarchive" in out["rollback_command"]

        assert ("POST", "/api/v1/environments/fs_sandbox_client_key/experiments/1/complete/", {
            "rollout_decision": "variant",
            "rollout_variant": 21,
        }) in mutations
        assert ("PATCH", "/api/v1/projects/1/features/10/", {"is_archived": True}) in mutations

        assert not (repo / "packages/web/src/Blank.tsx").exists()
        assert "workspace_onboarding_mode" not in (repo / "packages/web/src/Workspace.tsx").read_text(encoding="utf-8")

        branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        assert branch == "chore/retire-workspace-onboarding-mode"
    finally:
        server.shutdown()


def test_python_m_statguard_agent_entrypoint(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "Example.tsx").write_text("const flag = 'workspace_onboarding_mode';\n", encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "statguard_agent",
            "scan-dead-code",
            "--flag",
            "workspace_onboarding_mode",
            "--path",
            str(app_dir),
            "--json",
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    assert data["flag_name"] == "workspace_onboarding_mode"
    assert data["total_hits"] == 1

    bad_proc = subprocess.run(
        [sys.executable, "-m", "statguard_agent", "evaluate", "--mode", "cloud", "--env-key", ""],
        text=True,
        capture_output=True,
        cwd=str(tmp_path),
        env={"PATH": ""},
        check=False,
    )
    assert bad_proc.returncode == EXIT_ERROR
