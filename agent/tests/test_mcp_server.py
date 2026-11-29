"""Tests for StatGuard JSON-RPC 2.0 MCP stdio server (`statguard-mcp`)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

from statguard_agent.mcp_server import StatGuardMCPServer, main


def _start_mock_flagsmith_server(scenario: str) -> tuple[HTTPServer, list[tuple[str, str, Any]]]:
    mutations: list[tuple[str, str, Any]] = []

    srm_p_value: float | None = 0.78
    if scenario == "mirage":
        goal_c = {"n": 247, "sum": 75.0}
        goal_v = {"n": 255, "sum": 89.0}
        goal_inf: dict[str, Any] | None = {
            "lift": 0.1494,
            "ci_low": -0.141,
            "ci_high": 0.44,
            "chance_to_win": 0.842,
        }
        guard_c = {"n": 247, "sum": 20.0}
        guard_v = {"n": 255, "sum": 20.0}
        guard_inf: dict[str, Any] | None = {
            "lift": -0.03,
            "ci_low": -0.45,
            "ci_high": 0.39,
            "chance_to_win": 0.56,
        }
    elif scenario == "guardrail":
        goal_c = {"n": 400, "sum": 120.0}
        goal_v = {"n": 405, "sum": 186.0}
        goal_inf = {
            "lift": 0.5309,
            "ci_low": 0.25,
            "ci_high": 0.81,
            "chance_to_win": 0.9999,
        }
        guard_c = {"n": 400, "sum": 32.0}
        guard_v = {"n": 405, "sum": 89.0}
        guard_inf = {
            "lift": 1.7469,
            "ci_low": 0.72,
            "ci_high": 2.77,
            "chance_to_win": 0.0004,
        }
    elif scenario == "srm":
        srm_p_value = 0.0001
        goal_c = {"n": 400, "sum": 120.0}
        goal_v = {"n": 600, "sum": 270.0}
        goal_inf = {
            "lift": 0.50,
            "ci_low": 0.25,
            "ci_high": 0.75,
            "chance_to_win": 0.999,
        }
        guard_c = {"n": 400, "sum": 32.0}
        guard_v = {"n": 600, "sum": 48.0}
        guard_inf = {
            "lift": 0.0,
            "ci_low": -0.35,
            "ci_high": 0.35,
            "chance_to_win": 0.50,
        }
    elif scenario == "collecting":
        srm_p_value = None
        goal_c = {"n": 24, "sum": 7.0}
        goal_v = {"n": 25, "sum": 10.0}
        goal_inf = None
        guard_c = {"n": 24, "sum": 2.0}
        guard_v = {"n": 25, "sum": 2.0}
        guard_inf = None
    elif scenario == "converged":
        goal_c = {"n": 400, "sum": 120.0}
        goal_v = {"n": 405, "sum": 182.0}
        goal_inf = {
            "lift": 0.4979,
            "ci_low": 0.2286,
            "ci_high": 0.7673,
            "chance_to_win": 0.9998,
        }
        guard_c = {"n": 400, "sum": 32.0}
        guard_v = {"n": 405, "sum": 31.0}
        guard_inf = {
            "lift": -0.0432,
            "ci_low": -0.491,
            "ci_high": 0.404,
            "chance_to_win": 0.575,
        }
    else:
        raise ValueError(f"Unknown scenario: {scenario}")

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
            if scenario == "error_secret" and self.path.endswith("/results/"):
                self._send(500, {"detail": "boom"})
                return
            if self.path == "/api/v1/environments/fs_sandbox_client_key/":
                self._send(200, {"id": 1, "project": 1, "api_key": "fs_sandbox_client_key"})
            elif self.path == "/api/v1/environments/fs_sandbox_client_key/experiments/1/":
                self._send(
                    200,
                    {
                        "id": 1,
                        "name": "Workspace Onboarding Mode Test",
                        "status": "running",
                        "feature": 10,
                        "metrics": [
                            {"metric": 1, "expected_direction": "increase"},
                            {"metric": 2, "expected_direction": "not_increase"},
                        ],
                        "experiment_rollout": {
                            "feature_state_value": {"type": "string", "value": "blank_canvas"},
                            "multivariate_feature_state_values": [
                                {"multivariate_feature_option": 21, "percentage_allocation": 50}
                            ],
                        },
                    },
                )
            elif self.path == "/api/v1/environments/fs_sandbox_client_key/experiment-metrics/":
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
            elif self.path == "/api/v1/projects/1/features/10/":
                self._send(
                    200,
                    {
                        "id": 10,
                        "name": "workspace_onboarding_mode",
                        "multivariate_options": [
                            {"id": 21, "string_value": "preloaded_starter", "key": "preloaded_starter"}
                        ],
                    },
                )
            elif self.path == "/api/v1/environments/fs_sandbox_client_key/experiments/1/results/":
                self._send(
                    200,
                    {
                        "results": {
                            "as_of": "2026-11-28T20:00:00Z",
                            "payload": {
                                "srm_p_value": srm_p_value,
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


def _configure_sandbox_env(monkeypatch: pytest.MonkeyPatch, port: int) -> None:
    monkeypatch.setenv("STATGUARD_MODE", "sandbox")
    monkeypatch.setenv("FLAGSMITH_ADMIN_API_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("FLAGSMITH_ENVIRONMENT_KEY", "fs_sandbox_client_key")
    monkeypatch.setenv(f"FLAGSMITH_API_KEY_127_0_0_1_{port}", "fs_sandbox_admin_token")


def _create_fixture_app(root: Path) -> Path:
    app_dir = root / "app"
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
    (app_dir / "src/BlankCanvas.tsx").write_text(
        "// @statguard-flag-only-for: blank_canvas\nexport const Blank = true;\n",
        encoding="utf-8",
    )
    (app_dir / "src/experiment.test.tsx").write_text(
        "// @statguard-flag-only-during-experiment: workspace_onboarding_mode\nexport const t = 1;\n",
        encoding="utf-8",
    )
    return app_dir


def _decode_tool_result(resp: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    result = resp["result"]
    text = result["content"][0]["text"]
    return json.loads(text), bool(result["isError"])


def test_mcp_initialize_and_tools_list_schemas() -> None:
    server = StatGuardMCPServer()

    init_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "pytest-client", "version": "1.0"},
            },
        }
    )
    assert init_resp is not None
    assert init_resp["id"] == 1
    assert init_resp["result"]["protocolVersion"] == "2024-11-05"
    assert init_resp["result"]["serverInfo"]["name"] == "statguard-mcp"
    assert "tools" in init_resp["result"]["capabilities"]

    # Notification must produce no response
    notif_resp = server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert notif_resp is None

    ping_resp = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert ping_resp == {"jsonrpc": "2.0", "id": 2, "result": {}}

    list_resp = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert list_resp is not None
    tools = list_resp["result"]["tools"]
    names = [t["name"] for t in tools]
    assert names == [
        "statguard_inspect_experiment",
        "statguard_evaluate_gate",
        "statguard_promote_winner",
        "statguard_cleanup_flag_debt",
    ]

    by_name = {t["name"]: t for t in tools}
    for name, tool in by_name.items():
        schema = tool["inputSchema"]
        assert schema["type"] == "object", name
        assert schema["additionalProperties"] is False, name
        assert isinstance(schema["properties"], dict), name
        assert isinstance(schema["required"], list), name

    assert by_name["statguard_promote_winner"]["inputSchema"]["required"] == [
        "experiment_id",
        "human_approved",
        "approval_token",
    ]
    assert by_name["statguard_cleanup_flag_debt"]["inputSchema"]["required"] == [
        "flag_name",
        "winning_variant",
    ]

    # Protocol error cases
    bad_json = json.loads(server.handle_raw_line("{not valid json") or "{}")
    assert bad_json["error"]["code"] == -32700

    unknown_method = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
    assert unknown_method is not None and unknown_method["error"]["code"] == -32601

    unknown_tool = server.handle_message(
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "nope", "arguments": {}}}
    )
    assert unknown_tool is not None and unknown_tool["error"]["code"] == -32602


@pytest.mark.parametrize(
    ("scenario", "expected_verdict", "expected_gate_status", "expected_shippable"),
    [
        ("mirage", "BLOCKED_INCONCLUSIVE", "BLOCK_MIRAGE", False),
        ("guardrail", "BLOCKED_GUARDRAIL", "BLOCK_GUARDRAIL", False),
        ("srm", "BLOCKED_SRM", "BLOCK_SRM", False),
        ("collecting", "BLOCKED_COLLECTING_DATA", "COLLECTING", False),
        ("converged", "SHIP_READY", "READY_FOR_APPROVAL", True),
    ],
)
def test_inspect_and_evaluate_gate_across_all_verdicts(
    scenario: str,
    expected_verdict: str,
    expected_gate_status: str,
    expected_shippable: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_http, mutations = _start_mock_flagsmith_server(scenario)
    try:
        _configure_sandbox_env(monkeypatch, server_http.server_port)
        mcp = StatGuardMCPServer()

        inspect_resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "statguard_inspect_experiment",
                    "arguments": {"experiment_id": 1, "mode": "sandbox"},
                },
            }
        )
        assert inspect_resp is not None
        inspect_data, inspect_err = _decode_tool_result(inspect_resp)
        assert inspect_err is False
        assert inspect_data["experiment_id"] == 1
        assert inspect_data["experiment_name"] == "Workspace Onboarding Mode Test"
        assert inspect_data["feature_name"] == "workspace_onboarding_mode"
        assert inspect_data["verdict"] == expected_verdict
        assert inspect_data["gate_status"] == expected_gate_status
        assert "fs_sandbox_admin_token" not in json.dumps(inspect_data)

        eval_resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "statguard_evaluate_gate",
                    "arguments": {"experiment_id": 1, "mode": "sandbox"},
                },
            }
        )
        assert eval_resp is not None
        eval_data, eval_err = _decode_tool_result(eval_resp)
        assert eval_err is False
        assert eval_data["verdict"] == expected_verdict
        assert eval_data["gate_status"] == expected_gate_status
        assert eval_data["shippable"] is expected_shippable
        assert isinstance(eval_data["credible_intervals"], list)
        assert len(eval_data["credible_intervals"]) == 2
        if expected_shippable:
            assert eval_data["block_reasons"] == []
            assert eval_data["credible_intervals"][0]["crosses_zero"] is False
        else:
            assert len(eval_data["block_reasons"]) >= 1
        if scenario == "mirage":
            assert eval_data["credible_intervals"][0]["crosses_zero"] is True
        assert mutations == []
    finally:
        server_http.shutdown()


def test_inspect_experiment_redacts_secrets_on_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp = StatGuardMCPServer()
    secret_tok = "secret_org_token_xyz"
    monkeypatch.setenv("FLAGSMITH_API_KEY", secret_tok)

    # Trigger connection error on an unreachable port; verify secret is scrubbed
    resp = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "statguard_inspect_experiment",
                "arguments": {
                    "experiment_id": 1,
                    "mode": "cloud",
                    "env_key": "fake_cloud_env_key_12345",
                    "repo_root": str(tmp_path),
                },
            },
        }
    )
    assert resp is not None
    # Force an error containing the secret via FlagsmithClient failure or bad URL
    monkeypatch.setenv("FLAGSMITH_ADMIN_API_URL", f"http://127.0.0.1:1/{secret_tok}")
    resp2 = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {
                "name": "statguard_inspect_experiment",
                "arguments": {
                    "experiment_id": 1,
                    "mode": "cloud",
                    "env_key": "fake_cloud_env_key_12345",
                    "repo_root": str(tmp_path),
                },
            },
        }
    )
    assert resp2 is not None
    err_data, is_err = _decode_tool_result(resp2)
    assert is_err is True
    assert secret_tok not in json.dumps(err_data)


@pytest.mark.parametrize(
    "bad_args",
    [
        {"experiment_id": 1},
        {"experiment_id": 1, "human_approved": False, "approval_token": "APPROVE"},
        {"experiment_id": 1, "human_approved": "true", "approval_token": "APPROVE"},
        {"experiment_id": 1, "human_approved": True, "approval_token": "approve"},
        {"experiment_id": 1, "human_approved": True, "approval_token": "YES"},
        {"experiment_id": 1, "human_approved": True},
    ],
)
def test_promote_winner_hard_fails_without_explicit_human_approval(
    bad_args: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_http, mutations = _start_mock_flagsmith_server("converged")
    try:
        _configure_sandbox_env(monkeypatch, server_http.server_port)
        mcp = StatGuardMCPServer()

        resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {
                    "name": "statguard_promote_winner",
                    "arguments": {**bad_args, "mode": "sandbox"},
                },
            }
        )
        assert resp is not None
        data, is_err = _decode_tool_result(resp)
        assert is_err is True
        assert data["error"] == "RefusalError"
        assert data["code"] == "HUMAN_APPROVAL_REQUIRED"
        assert data["mutations_performed"] == []
        assert mutations == []
    finally:
        server_http.shutdown()


@pytest.mark.parametrize(
    ("scenario", "expected_verdict", "expected_gate_status"),
    [
        ("mirage", "BLOCKED_INCONCLUSIVE", "BLOCK_MIRAGE"),
        ("guardrail", "BLOCKED_GUARDRAIL", "BLOCK_GUARDRAIL"),
        ("srm", "BLOCKED_SRM", "BLOCK_SRM"),
        ("collecting", "BLOCKED_COLLECTING_DATA", "COLLECTING"),
    ],
)
def test_promote_winner_refuses_even_with_approval_when_gate_blocked(
    scenario: str,
    expected_verdict: str,
    expected_gate_status: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_http, mutations = _start_mock_flagsmith_server(scenario)
    try:
        _configure_sandbox_env(monkeypatch, server_http.server_port)
        mcp = StatGuardMCPServer()

        resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {
                    "name": "statguard_promote_winner",
                    "arguments": {
                        "experiment_id": 1,
                        "human_approved": True,
                        "approval_token": "APPROVE",
                        "mode": "sandbox",
                    },
                },
            }
        )
        assert resp is not None
        data, is_err = _decode_tool_result(resp)
        assert is_err is True
        assert data["error"] == "RefusalError"
        assert data["code"] == "GATE_BLOCKED"
        assert data["verdict"] == expected_verdict
        assert data["gate_status"] == expected_gate_status
        assert data["mutations_performed"] == []
        assert mutations == []
    finally:
        server_http.shutdown()


def test_promote_winner_succeeds_only_with_approval_and_ready_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_http, mutations = _start_mock_flagsmith_server("converged")
    try:
        _configure_sandbox_env(monkeypatch, server_http.server_port)
        monkeypatch.setattr("statguard_agent.client.FlagsmithClient._discover_cli", staticmethod(lambda: None))
        mcp = StatGuardMCPServer()

        resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 22,
                "method": "tools/call",
                "params": {
                    "name": "statguard_promote_winner",
                    "arguments": {
                        "experiment_id": 1,
                        "human_approved": True,
                        "approval_token": "APPROVE",
                        "mode": "sandbox",
                    },
                },
            }
        )
        assert resp is not None
        data, is_err = _decode_tool_result(resp)
        assert is_err is False
        assert data["promoted"] is True
        assert data["verdict"] == "SHIP_READY"
        assert data["gate_status"] == "READY_FOR_APPROVAL"
        assert data["winning_variant"] == "preloaded_starter"
        assert data["winning_variant_id"] == 21
        assert data["completed_experiment"] is True
        assert data["archived_feature"] is True
        assert data["archive_method"] == "rest_fallback"

        assert ("POST", "/api/v1/environments/fs_sandbox_client_key/experiments/1/complete/", {
            "rollout_decision": "variant",
            "rollout_variant": 21,
        }) in mutations
        assert ("PATCH", "/api/v1/projects/1/features/10/", {"is_archived": True}) in mutations
    finally:
        server_http.shutdown()


def test_cleanup_flag_debt_dry_run_and_approved_apply(tmp_path: Path) -> None:
    _create_fixture_app(tmp_path)
    mcp = StatGuardMCPServer()

    # 1. Default dry-run returns deterministic diff + PR payload without modifying disk
    dry_resp = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 30,
            "method": "tools/call",
            "params": {
                "name": "statguard_cleanup_flag_debt",
                "arguments": {
                    "flag_name": "workspace_onboarding_mode",
                    "winning_variant": "preloaded_starter",
                    "winning_variant_id": 21,
                    "experiment_id": 1,
                    "repo_root": str(tmp_path),
                },
            },
        }
    )
    assert dry_resp is not None
    dry_data, dry_err = _decode_tool_result(dry_resp)
    assert dry_err is False
    assert dry_data["dry_run"] is True
    assert dry_data["applied"] is False
    assert dry_data["modified_files"] == ["src/Workspace.tsx"]
    assert dry_data["deleted_files"] == ["src/BlankCanvas.tsx", "src/experiment.test.tsx"]
    assert "-const mode = useExperiment('workspace_onboarding_mode').value;" in dry_data["diff"]
    assert "+const mode = 'preloaded_starter';" in dry_data["diff"]
    assert dry_data["branch_name"] == "chore/retire-workspace-onboarding-mode"
    assert dry_data["pr_payload"]["title"] == "chore: retire workspace_onboarding_mode and ship preloaded_starter"
    assert dry_data["pr_payload"]["mode"] == "dry-run"
    assert (tmp_path / "app/src/BlankCanvas.tsx").exists()

    # 2. apply=True without approval must refuse without mutating disk
    unapproved_resp = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 31,
            "method": "tools/call",
            "params": {
                "name": "statguard_cleanup_flag_debt",
                "arguments": {
                    "flag_name": "workspace_onboarding_mode",
                    "winning_variant": "preloaded_starter",
                    "repo_root": str(tmp_path),
                    "apply": True,
                },
            },
        }
    )
    assert unapproved_resp is not None
    unapproved_data, unapproved_err = _decode_tool_result(unapproved_resp)
    assert unapproved_err is True
    assert unapproved_data["code"] == "HUMAN_APPROVAL_REQUIRED"
    assert (tmp_path / "app/src/BlankCanvas.tsx").exists()

    # 3. apply=True with approval cleans files and verifies build & tests
    if shutil.which("npm"):
        apply_resp = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 32,
                "method": "tools/call",
                "params": {
                    "name": "statguard_cleanup_flag_debt",
                    "arguments": {
                        "flag_name": "workspace_onboarding_mode",
                        "winning_variant": "preloaded_starter",
                        "repo_root": str(tmp_path),
                        "apply": True,
                        "human_approved": True,
                        "approval_token": "APPROVE",
                    },
                },
            }
        )
        assert apply_resp is not None
        apply_data, apply_err = _decode_tool_result(apply_resp)
        assert apply_err is False
        assert apply_data["applied"] is True
        assert apply_data["remaining_references"] == 0
        assert apply_data["build_passed"] is True
        assert apply_data["tests_passed"] is True
        assert not (tmp_path / "app/src/BlankCanvas.tsx").exists()
        assert not (tmp_path / "app/src/experiment.test.tsx").exists()
        assert "workspace_onboarding_mode" not in (tmp_path / "app/src/Workspace.tsx").read_text(encoding="utf-8")


def test_statguard_mcp_stdio_subprocess_roundtrip() -> None:
    server_http, _ = _start_mock_flagsmith_server("mirage")
    try:
        venv_bin = Path(sys.executable).parent / "statguard-mcp"
        cmd = [str(venv_bin)] if venv_bin.exists() else [sys.executable, "-m", "statguard_agent.mcp_server"]

        requests = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "statguard_evaluate_gate",
                        "arguments": {"experiment_id": 1, "mode": "sandbox"},
                    },
                }
            ),
        ]
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "STATGUARD_MODE": "sandbox",
            "FLAGSMITH_ADMIN_API_URL": f"http://127.0.0.1:{server_http.server_port}",
            "FLAGSMITH_ENVIRONMENT_KEY": "fs_sandbox_client_key",
            f"FLAGSMITH_API_KEY_127_0_0_1_{server_http.server_port}": "fs_sandbox_admin_token",
        }
        proc = subprocess.run(
            cmd,
            input="\n".join(requests) + "\n",
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        lines = [json.loads(ln) for ln in proc.stdout.strip().splitlines() if ln.strip()]
        # 3 responses (notification produces none)
        assert [r["id"] for r in lines] == [1, 2, 3]
        assert len(lines[1]["result"]["tools"]) == 4
        gate_payload, is_err = _decode_tool_result(lines[2])
        assert is_err is False
        assert gate_payload["gate_status"] == "BLOCK_MIRAGE"
        assert gate_payload["verdict"] == "BLOCKED_INCONCLUSIVE"
    finally:
        server_http.shutdown()


def test_main_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["--version"])
    assert rc == 0
    assert "statguard-mcp" in capsys.readouterr().out
