"""Unit tests for multi-mode FlagsmithClient, .env precedence, auth schemes, CLI v2+, and 429 handling."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest

from statguard_agent.client import (
    FlagsmithClient,
    SecretRedactor,
    StatGuardApiError,
    StatGuardConfigError,
    host_scoped_var_name,
    load_config,
)


def test_host_scoped_var_name() -> None:
    assert host_scoped_var_name("FLAGSMITH_API_KEY", "http://127.0.0.1:8000") == (
        "FLAGSMITH_API_KEY_127_0_0_1_8000"
    )
    assert host_scoped_var_name("FLAGSMITH_API_KEY", "http://my-host.local:9000") == (
        "FLAGSMITH_API_KEY_my__host_local_9000"
    )


def test_load_config_sandbox_autodetect_respects_existing_env(tmp_path: Path) -> None:
    (tmp_path / ".env.sandbox").write_text(
        "\n".join(
            [
                "STATGUARD_MODE=sandbox",
                "FLAGSMITH_ADMIN_API_URL=http://127.0.0.1:8000",
                "FLAGSMITH_ENVIRONMENT_KEY=fs_sandbox_client_key",
                "FLAGSMITH_API_KEY_127_0_0_1_8000=fs_sandbox_admin_token",
            ]
        ),
        encoding="utf-8",
    )

    cfg = load_config(
        mode="sandbox",
        repo_root=tmp_path,
        environ={"FLAGSMITH_ADMIN_API_URL": "http://127.0.0.1:9123"},
    )
    assert cfg.mode == "sandbox"
    assert cfg.admin_api_url == "http://127.0.0.1:9123"
    assert cfg.env_key == "fs_sandbox_client_key"
    assert cfg.api_key == "fs_sandbox_admin_token"


def test_load_config_reads_dotenv_mode_before_defaulting_to_sandbox(tmp_path: Path) -> None:
    """Fix #70 BUG 3: .env STATGUARD_MODE=cloud (or real keys) must beat .env.sandbox."""
    (tmp_path / ".env.sandbox").write_text(
        "STATGUARD_MODE=sandbox\nFLAGSMITH_ENVIRONMENT_KEY=fs_sandbox_client_key\n",
        encoding="utf-8",
    )
    cloud_tok = "org_prefix." + "cloud_456"
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "STATGUARD_MODE=cloud",
                "FLAGSMITH_ENVIRONMENT_KEY=env_cloud_live_123",
                f"FLAGSMITH_API_KEY={cloud_tok}",
            ]
        ),
        encoding="utf-8",
    )

    cfg = load_config(repo_root=tmp_path, environ={})
    assert cfg.mode == "cloud"
    assert cfg.admin_api_url == "https://api.flagsmith.com"
    assert cfg.env_key == "env_cloud_live_123"
    assert cfg.api_key == cloud_tok
    assert cfg.auth_scheme == "api-key"


def test_load_config_autodetects_oss_and_sandbox_fallback(tmp_path: Path) -> None:
    (tmp_path / ".env.sandbox").write_text(
        "STATGUARD_MODE=sandbox\nFLAGSMITH_ENVIRONMENT_KEY=fs_sandbox_client_key\n",
        encoding="utf-8",
    )
    # 1. Placeholder .env falls back cleanly to sandbox
    (tmp_path / ".env").write_text(
        "FLAGSMITH_ENVIRONMENT_KEY=your_client_side_environment_key\nFLAGSMITH_API_KEY=your_organisation_api_token\n",
        encoding="utf-8",
    )
    cfg_sb = load_config(repo_root=tmp_path, environ={})
    assert cfg_sb.mode == "sandbox"

    # 2. Non-cloud OSS URL + non-dotted OSS Api-Key auto-detects `oss` mode
    oss_tok = "oss_tok_" + "xyz123"
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "FLAGSMITH_ADMIN_API_URL=http://oss-flags.internal:8080",
                "FLAGSMITH_ENVIRONMENT_KEY=env_oss_client_123",
                f"FLAGSMITH_API_KEY={oss_tok}",
            ]
        ),
        encoding="utf-8",
    )
    cfg_oss = load_config(repo_root=tmp_path, environ={})
    assert cfg_oss.mode == "oss"
    assert cfg_oss.admin_api_url == "http://oss-flags.internal:8080"
    assert cfg_oss.auth_scheme == "api-key"


def test_auth_scheme_supports_nondotted_oss_api_key_and_bearer_oauth(tmp_path: Path) -> None:
    # Non-dotted OSS Api-Key must send `Authorization: Api-Key ...`, never `Bearer`
    nondotted_tok = "oss_key_" + "abc123"
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "STATGUARD_MODE=oss",
                "FLAGSMITH_ADMIN_API_URL=http://localhost:8000",
                "FLAGSMITH_ENVIRONMENT_KEY=oss_env_123",
                f"FLAGSMITH_API_KEY={nondotted_tok}",
            ]
        ),
        encoding="utf-8",
    )
    cfg_oss = load_config(repo_root=tmp_path, environ={})
    assert cfg_oss.auth_scheme == "api-key"

    seen_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("Authorization", ""))
        return httpx.Response(200, json={"id": 1, "name": "Dev", "project": 1})

    with FlagsmithClient(cfg_oss, transport=httpx.MockTransport(handler)) as client:
        client.get_environment()
    assert seen_headers[-1] == f"Api-Key {nondotted_tok}"

    # Explicit FLAGSMITH_AUTH_SCHEME=bearer or FLAGSMITH_ACCESS_TOKEN sends `Bearer`
    cfg_bearer = load_config(
        mode="oss",
        repo_root=tmp_path,
        environ={
            "FLAGSMITH_AUTH_SCHEME": "bearer",
            "FLAGSMITH_ACCESS_TOKEN": "oauth_tok_789",
        },
    )
    assert cfg_bearer.auth_scheme == "bearer"
    with FlagsmithClient(cfg_bearer, transport=httpx.MockTransport(handler)) as client:
        client.get_environment()
    assert seen_headers[-1] == "Bearer oauth_tok_789"


def test_flagsmith_login_credentials_file_fallback(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "xdg" / "flagsmith"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "credentials.json").write_text(
        json.dumps(
            {
                "https://api.flagsmith.com": {
                    "access_token": "oauth_from_login_file_123",
                    "token_type": "Bearer",
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(
        mode="cloud",
        repo_root=tmp_path,
        environ={
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            "FLAGSMITH_ENVIRONMENT_KEY": "env_cloud_123",
        },
    )
    assert cfg.api_key == "oauth_from_login_file_123"
    assert cfg.auth_scheme == "bearer"
    assert cfg.auth_source == "oauth_file"


def test_load_config_cloud_requires_real_credentials(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "STATGUARD_MODE=cloud\nFLAGSMITH_ENVIRONMENT_KEY=your_client_side_environment_key\n",
        encoding="utf-8",
    )
    with pytest.raises(StatGuardConfigError):
        load_config(mode="cloud", repo_root=tmp_path, environ={})


def test_load_config_cloud_does_not_hit_edge_for_admin_url(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "STATGUARD_MODE=cloud",
                "FLAGSMITH_API_URL=https://edge.api.flagsmith.com/api/v1/",
                "FLAGSMITH_ENVIRONMENT_KEY=env_cloud_123",
                "FLAGSMITH_API_KEY=secret_org_token_xyz",
            ]
        ),
        encoding="utf-8",
    )
    cfg = load_config(mode="cloud", repo_root=tmp_path, environ={})
    assert cfg.mode == "cloud"
    assert cfg.admin_api_url == "https://api.flagsmith.com"
    assert cfg.env_key == "env_cloud_123"
    assert cfg.api_key == "secret_org_token_xyz"


def test_secret_redactor_strips_tokens_from_errors(tmp_path: Path) -> None:
    secret_tok = "org_tok_super_secret_987654"
    server_tok = "ser.server_secret_abc123"
    (tmp_path / ".env").write_text(
        f"FLAGSMITH_API_KEY={secret_tok}\nFLAGSMITH_ENVIRONMENT_KEY=env_public_key\n",
        encoding="utf-8",
    )
    cfg = load_config(mode="cloud", repo_root=tmp_path, environ={})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            text=f"Upstream rejected Api-Key {secret_tok} and {server_tok}",
        )

    transport = httpx.MockTransport(handler)
    with FlagsmithClient(cfg, transport=transport) as client:
        with pytest.raises(StatGuardApiError) as exc_info:
            client.get_experiment(1)

    msg = str(exc_info.value)
    assert secret_tok not in msg
    assert server_tok not in msg
    assert "<REDACTED>" in msg

    redactor = SecretRedactor([secret_tok])
    assert redactor.redact("Authorization: Bearer my_bearer_token_123") == (
        "Authorization: Bearer <REDACTED>"
    )


def test_refresh_results_handles_429_gracefully(tmp_path: Path) -> None:
    cfg = load_config(mode="sandbox", repo_root=tmp_path, environ={})
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/results/refresh/"):
            return httpx.Response(
                429,
                headers={"Retry-After": "240"},
                json={"detail": "Refresh throttled; once per 5 minutes"},
            )
        if request.url.path.endswith("/results/"):
            return httpx.Response(200, json={"results": {"payload": {"srm_p_value": 0.71, "metrics": []}}})
        return httpx.Response(404)

    with FlagsmithClient(cfg, transport=httpx.MockTransport(handler)) as client:
        refresh = client.refresh_results(1)
        assert refresh.refreshed is False
        assert refresh.rate_limited is True
        assert refresh.retry_after == "240"

        cached = client.get_results(1)
        assert cached["results"]["payload"]["srm_p_value"] == 0.71

    assert calls == [
        ("POST", "/api/v1/environments/fs_sandbox_client_key/experiments/1/results/refresh/"),
        ("GET", "/api/v1/environments/fs_sandbox_client_key/experiments/1/results/"),
    ]


def test_cli_api_and_archive_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load_config(mode="sandbox", repo_root=tmp_path, environ={})
    cfg.project_id = 1

    recorded_cmds: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(cmd, *, input=None, text=None, capture_output=None, env=None, check=None):
        recorded_cmds.append((list(cmd), dict(env or {})))
        if "api" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"id": 1, "status": "running"}), stderr=""
            )
        # Simulate `flagsmith feature update ... --archive` failing so REST PATCH fallback executes
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not supported on sandbox")

    monkeypatch.setattr("statguard_agent.client.subprocess.run", fake_run)

    patch_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH" and request.url.path == "/api/v1/projects/1/features/10/":
            patch_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": 10, "is_archived": True})
        return httpx.Response(404)

    with FlagsmithClient(
        cfg,
        transport=httpx.MockTransport(handler),
        cli_executable="/usr/local/bin/flagsmith",
    ) as client:
        api_res = client.cli_api("api/v1/environments/fs_sandbox_client_key/experiments/1/", jq=".id")
        assert api_res == {"id": 1, "status": "running"}
        assert "--jq" in recorded_cmds[0][0]
        assert recorded_cmds[0][1]["FLAGSMITH_ACCESS_TOKEN_127_0_0_1_8000"] == "fs_sandbox_admin_token"
        assert "FLAGSMITH_API_KEY_127_0_0_1_8000" not in recorded_cmds[0][1]
        assert recorded_cmds[0][1]["FLAGSMITH_API_URL"] == "http://127.0.0.1:8000"

        archived, method = client.archive_feature(
            project_id=1,
            feature_id=10,
            feature_name="workspace_onboarding_mode",
        )
        assert archived is True
        assert method == "rest_fallback"
        assert patch_bodies == [{"is_archived": True}]


def test_cli_env_uses_master_api_key_when_dotted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load_config(
        mode="sandbox",
        repo_root=tmp_path,
        environ={"FLAGSMITH_API_KEY_127_0_0_1_8000": "org_prefix.master_secret_123"},
    )
    recorded_envs: list[dict[str, str]] = []

    def fake_run(cmd, *, input=None, text=None, capture_output=None, env=None, check=None):
        recorded_envs.append(dict(env or {}))
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    monkeypatch.setattr("statguard_agent.client.subprocess.run", fake_run)
    with FlagsmithClient(cfg, cli_executable="/usr/local/bin/flagsmith") as client:
        client.cli_api("api/v1/organisations/")

    assert recorded_envs[0]["FLAGSMITH_API_KEY_127_0_0_1_8000"] == "org_prefix.master_secret_123"
    assert "FLAGSMITH_ACCESS_TOKEN_127_0_0_1_8000" not in recorded_envs[0]


def test_archive_feature_handles_cli_v2_null_is_archived_and_readback_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(mode="sandbox", repo_root=tmp_path, environ={})

    def fake_run(cmd, *, input=None, text=None, capture_output=None, env=None, check=None):
        assert "feature" in cmd and "update" in cmd and "--archive" in cmd
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout='{"id":10,"is_archived":null,"name":"workspace_onboarding_mode"}',
            stderr="✓ Updated feature workspace_onboarding_mode (10)\n",
        )

    monkeypatch.setattr("statguard_agent.client.subprocess.run", fake_run)

    # Case 1: readback unavailable (500) -> trusts CLI exit 0 without crashing
    with FlagsmithClient(
        cfg,
        transport=httpx.MockTransport(lambda req: httpx.Response(500)),
        cli_executable="/usr/local/bin/flagsmith",
    ) as client:
        archived, method = client.archive_feature(
            project_id=1,
            feature_id=10,
            feature_name="workspace_onboarding_mode",
        )
        assert archived is True
        assert method == "cli"

    # Case 2: readback returns is_archived: False -> falls back to REST PATCH
    patch_calls: list[dict] = []

    def handler_unarchived(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"id": 10, "is_archived": False})
        if request.method == "PATCH":
            patch_calls.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": 10, "is_archived": True})
        return httpx.Response(404)

    with FlagsmithClient(
        cfg,
        transport=httpx.MockTransport(handler_unarchived),
        cli_executable="/usr/local/bin/flagsmith",
    ) as client:
        archived2, method2 = client.archive_feature(
            project_id=1,
            feature_id=10,
            feature_name="workspace_onboarding_mode",
        )
        assert archived2 is True
        assert method2 == "rest_fallback"
        assert patch_calls == [{"is_archived": True}]
