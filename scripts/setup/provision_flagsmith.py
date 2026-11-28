#!/usr/bin/env python3
"""Idempotent Flagsmith Cloud & Local Sandbox provisioner via Flagsmith CLI v2+.

Reads `.env` (cloud mode) or `.env.sandbox` (sandbox mode) from disk without
ever printing or logging secrets, resolves the project ID automatically from
FLAGSMITH_ENVIRONMENT_KEY, verifies warehouse connectivity, creates
`workspace_onboarding_mode` + keyed `preloaded_starter` variant, creates
`first_run_completed` and `session_reset_or_error` metrics, creates the 50/50
experiment, and starts it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[2]

FEATURE_NAME = "workspace_onboarding_mode"
CONTROL_VALUE = "blank_canvas"
VARIANT_VALUE = "preloaded_starter"
VARIANT_KEY = "preloaded_starter"

PRIMARY_METRIC_NAME = "First Run Completed"
PRIMARY_EVENT = "first_run_completed"
GUARDRAIL_METRIC_NAME = "Session Reset or Error"
GUARDRAIL_EVENT = "session_reset_or_error"
EXPERIMENT_NAME = "Workspace Onboarding Mode Test"
EXPERIMENT_HYPOTHESIS = (
    "Preloaded starter spec increases first_run_completed without raising session_reset_or_error"
)

PLACEHOLDER_VALUES = {
    "",
    "your_client_side_environment_key",
    "your_organisation_api_token",
    "ser.your_server_side_environment_key_optional",
}


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a dotenv file without executing shell code or printing secrets."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        values[key] = val
    return values


def update_env_non_secret_ids(path: Path, updates: dict[str, str]) -> None:
    """Safely update non-secret IDs in an env file, preserving all other lines and permissions."""
    if not path.is_file():
        return
    original_lines = path.read_text(encoding="utf-8").splitlines()
    remaining = dict(updates)
    new_lines: list[str] = []
    for line in original_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in remaining:
                new_lines.append(f"{k}={remaining.pop(k)}")
                continue
        new_lines.append(line)
    for k, v in remaining.items():
        new_lines.append(f"{k}={v}")
    path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def host_scoped_env_var(prefix: str, admin_url: str) -> str:
    """Compute Flagsmith CLI v2+ host-scoped credential env var name."""
    parsed = urlparse(admin_url)
    host_port = parsed.netloc
    sanitized = host_port.replace("-", "__").replace(".", "_").replace(":", "_")
    return f"{prefix}_{sanitized}"


def resolve_flagsmith_bin() -> str:
    local_bin = str(Path.home() / ".local" / "bin")
    path_env = f"{local_bin}:{os.environ.get('PATH', '')}"
    found = shutil.which("flagsmith", path=path_env)
    if not found:
        raise RuntimeError(
            "Flagsmith CLI not found. Run scripts/setup/setup.sh to install v2.0.0."
        )
    return found


def check_cli_version(flagsmith_bin: str) -> str:
    proc = subprocess.run(
        [flagsmith_bin, "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    out = (proc.stdout or proc.stderr).strip()
    if proc.returncode != 0 or not re.search(r"v?2\.", out):
        raise RuntimeError(
            f"Flagsmith CLI v2+ required (found: {out!r}). Run scripts/setup/setup.sh."
        )
    return out


class FlagsmithCLIClient:
    """Wrapper around Flagsmith CLI v2+ ensuring host-scoped credentials and zero secret leakage."""

    def __init__(
        self,
        *,
        flagsmith_bin: str,
        admin_url: str,
        env_key: str,
        api_key: str | None,
    ) -> None:
        self.flagsmith_bin = flagsmith_bin
        self.admin_url = admin_url.rstrip("/")
        self.env_key = env_key
        self.project_id: int | None = None
        self.sub_env = dict(os.environ)
        self.sub_env["PATH"] = f"{Path.home() / '.local' / 'bin'}:{self.sub_env.get('PATH', '')}"
        # Strip ambient FLAGSMITH_* variables so cloud vs sandbox modes stay isolated.
        for k in list(self.sub_env):
            if k.startswith("FLAGSMITH_"):
                del self.sub_env[k]

        if api_key:
            is_default_host = self.admin_url == "https://api.flagsmith.com"
            use_master_key = "." in api_key and not api_key.startswith("ser.")
            if use_master_key:
                var_name = (
                    "FLAGSMITH_API_KEY"
                    if is_default_host
                    else host_scoped_env_var("FLAGSMITH_API_KEY", self.admin_url)
                )
            else:
                var_name = (
                    "FLAGSMITH_ACCESS_TOKEN"
                    if is_default_host
                    else host_scoped_env_var("FLAGSMITH_ACCESS_TOKEN", self.admin_url)
                )
            self.sub_env[var_name] = api_key

        if self.env_key:
            if self.admin_url == "https://api.flagsmith.com":
                self.sub_env["FLAGSMITH_ENVIRONMENT_KEY"] = self.env_key
            else:
                self.sub_env[host_scoped_env_var("FLAGSMITH_ENVIRONMENT_KEY", self.admin_url)] = (
                    self.env_key
                )

    def _base_flags(self, *, include_project: bool = False) -> list[str]:
        flags = ["--api-url", self.admin_url, "--no-input"]
        if include_project and self.project_id is not None:
            flags.extend(["--project", str(self.project_id), "--environment", self.env_key])
        return flags

    def run_cli(
        self,
        args: list[str],
        *,
        stdin_json: Any | None = None,
        include_project: bool = False,
        expect_json: bool = True,
    ) -> Any:
        cmd = [self.flagsmith_bin, *args, *self._base_flags(include_project=include_project)]
        if expect_json and "--json" not in cmd:
            cmd.append("--json")
        input_text = json.dumps(stdin_json) if stdin_json is not None else None
        proc = subprocess.run(
            cmd,
            input=input_text,
            capture_output=True,
            text=True,
            env=self.sub_env,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            # Never echo credentials if CLI stderr mentions anything unexpected.
            raise RuntimeError(f"CLI command failed ({' '.join(args[:3])}): {err}")
        if not expect_json:
            return proc.stdout.strip()
        raw = proc.stdout.strip()
        if not raw:
            return {}
        return json.loads(raw)

    def api(
        self,
        path: str,
        *,
        method: str = "GET",
        body: Any | None = None,
    ) -> Any:
        args = ["api", path.lstrip("/")]
        if method != "GET":
            args.extend(["-X", method])
        if body is not None:
            args.extend(["--input", "-"])
        return self.run_cli(args, stdin_json=body, expect_json=True)


def _extract_list(resp: Any) -> list[dict[str, Any]]:
    if isinstance(resp, list):
        return resp
    if isinstance(resp, dict) and isinstance(resp.get("results"), list):
        return resp["results"]
    return []


def _has_cli_oauth_session(flagsmith_bin: str, admin_url: str) -> bool:
    proc = subprocess.run(
        [flagsmith_bin, "auth", "token", "--api-url", admin_url, "--no-input"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def provision(mode: str, env_file: Path, *, update_env: bool) -> dict[str, Any]:
    file_vars = parse_env_file(env_file)

    def get_cfg(key: str, default: str = "") -> str:
        return file_vars.get(key) or os.environ.get(key) or default

    if mode == "sandbox":
        admin_url = get_cfg("FLAGSMITH_ADMIN_API_URL", "http://127.0.0.1:8000").rstrip("/")
        env_key = (
            file_vars.get("FLAGSMITH_ENVIRONMENT_KEY")
            or file_vars.get("FLAGSMITH_CLIENT_KEY")
            or file_vars.get("VITE_FLAGSMITH_ENV_KEY")
            or "fs_sandbox_client_key"
        )
        scoped_api_var = host_scoped_env_var("FLAGSMITH_API_KEY", admin_url)
        api_key = (
            file_vars.get(scoped_api_var)
            or file_vars.get("FLAGSMITH_API_KEY")
            or "fs_sandbox_admin_token"
        )
    else:
        admin_url = get_cfg("FLAGSMITH_ADMIN_API_URL", "https://api.flagsmith.com").rstrip("/")
        env_key = (
            get_cfg("FLAGSMITH_ENVIRONMENT_KEY")
            or get_cfg("FLAGSMITH_CLIENT_KEY")
            or get_cfg("VITE_FLAGSMITH_ENV_KEY")
        )
        api_key = get_cfg("FLAGSMITH_API_KEY")
        if api_key in PLACEHOLDER_VALUES:
            api_key = ""

    if env_key in PLACEHOLDER_VALUES:
        raise RuntimeError(
            f"Missing FLAGSMITH_ENVIRONMENT_KEY / FLAGSMITH_CLIENT_KEY in {env_file.name}."
        )

    flagsmith_bin = resolve_flagsmith_bin()
    cli_version = check_cli_version(flagsmith_bin)

    if mode == "cloud" and not api_key and not _has_cli_oauth_session(flagsmith_bin, admin_url):
        raise RuntimeError(
            "Missing Cloud Admin credentials: set FLAGSMITH_API_KEY in .env or run 'flagsmith login'."
        )

    client = FlagsmithCLIClient(
        flagsmith_bin=flagsmith_bin,
        admin_url=admin_url,
        env_key=env_key,
        api_key=api_key or None,
    )

    # 1. Auto-resolve project ID from environment key
    env_info = client.api(f"api/v1/environments/{env_key}/")
    project_id = int(env_info["project"])
    client.project_id = project_id

    # 2. Verify warehouse connection
    warehouses = _extract_list(client.api(f"api/v1/environments/{env_key}/warehouse-connections/"))
    if not warehouses:
        raise RuntimeError(
            "No warehouse connection configured for this environment. "
            "Enable the Flagsmith Managed Warehouse in Flagsmith UI -> Experimentation -> Warehouses."
        )
    primary_wh = warehouses[0]
    warehouse_status = str(primary_wh.get("status", "unknown"))
    warehouse_type = str(primary_wh.get("warehouse_type", "unknown"))
    if warehouse_status == "errored":
        raise RuntimeError(
            f"Warehouse connection is errored ({primary_wh.get('status_detail')}). Check Flagsmith UI."
        )

    # 3. Idempotently create feature + keyed variant using CLI v2+ feature commands
    features_resp = client.api(f"api/v1/projects/{project_id}/features/?is_archived=false")
    features = _extract_list(features_resp)
    feature = next((f for f in features if f.get("name") == FEATURE_NAME), None)
    if feature is None:
        client.run_cli(
            [
                "feature",
                "create",
                FEATURE_NAME,
                "--value",
                CONTROL_VALUE,
                "--enabled",
                "--description",
                "Controls workspace onboarding mode (blank_canvas vs preloaded_starter)",
            ],
            include_project=True,
        )
        features = _extract_list(client.api(f"api/v1/projects/{project_id}/features/?is_archived=false"))
        feature = next((f for f in features if f.get("name") == FEATURE_NAME), None)
        if feature is None:
            raise RuntimeError(f"Failed to verify created feature {FEATURE_NAME}.")

    feature_id = int(feature["id"])
    feature_detail = client.api(f"api/v1/projects/{project_id}/features/{feature_id}/")
    mv_options = feature_detail.get("multivariate_options") or []
    variant_opt = next((o for o in mv_options if o.get("key") == VARIANT_KEY), None)
    if variant_opt is None:
        client.run_cli(
            [
                "feature",
                "variant",
                "add",
                FEATURE_NAME,
                "--value",
                VARIANT_VALUE,
                "--key",
                VARIANT_KEY,
                "--weight",
                "0",
            ],
            include_project=True,
            expect_json=False,
        )
        feature_detail = client.api(f"api/v1/projects/{project_id}/features/{feature_id}/")
        mv_options = feature_detail.get("multivariate_options") or []
        variant_opt = next((o for o in mv_options if o.get("key") == VARIANT_KEY), None)
        if variant_opt is None:
            raise RuntimeError(f"Failed to verify keyed variant {VARIANT_KEY} on {FEATURE_NAME}.")

    variant_option_id = int(variant_opt["id"])

    # 4. Idempotently create primary & guardrail occurrence metrics
    existing_metrics = _extract_list(client.api(f"api/v1/environments/{env_key}/experiment-metrics/"))

    def ensure_metric(name: str, event_name: str, direction: str, description: str) -> int:
        found = next(
            (
                m
                for m in existing_metrics
                if (m.get("definition") or {}).get("event") == event_name or m.get("name") == name
            ),
            None,
        )
        if found is not None:
            return int(found["id"])
        created = client.api(
            f"api/v1/environments/{env_key}/experiment-metrics/",
            method="POST",
            body={
                "name": name,
                "description": description,
                "aggregation": "occurrence",
                "direction": direction,
                "definition": {"version": 1, "event": event_name},
            },
        )
        return int(created["id"])

    primary_metric_id = ensure_metric(
        PRIMARY_METRIC_NAME,
        PRIMARY_EVENT,
        "up",
        "Visitor executes their first valid spec run in Workspace Sandbox",
    )
    guardrail_metric_id = ensure_metric(
        GUARDRAIL_METRIC_NAME,
        GUARDRAIL_EVENT,
        "down",
        "Guardrail tracking workspace resets or validation/runtime errors",
    )

    # 5. Idempotently create & start 50/50 experiment
    experiments = _extract_list(client.api(f"api/v1/environments/{env_key}/experiments/"))
    active_exp = next(
        (
            e
            for e in experiments
            if (
                (isinstance(e.get("feature"), dict) and e["feature"].get("id") == feature_id)
                or e.get("feature") == feature_id
            )
            and e.get("status") != "completed"
        ),
        None,
    )

    if active_exp is None:
        created_exp = client.api(
            f"api/v1/environments/{env_key}/experiments/",
            method="POST",
            body={
                "feature": feature_id,
                "name": EXPERIMENT_NAME,
                "hypothesis": EXPERIMENT_HYPOTHESIS,
                "metrics": [
                    {"metric": primary_metric_id, "expected_direction": "increase"},
                    {"metric": guardrail_metric_id, "expected_direction": "not_increase"},
                ],
                "experiment_rollout": {
                    "enabled": True,
                    "rollout_percentage": 100,
                    "feature_state_value": {"type": "string", "value": CONTROL_VALUE},
                    "multivariate_feature_state_values": [
                        {
                            "multivariate_feature_option": variant_option_id,
                            "percentage_allocation": 50,
                        }
                    ],
                },
            },
        )
        experiment_id = int(created_exp["id"])
        exp_status = str(created_exp.get("status", "created"))
    else:
        experiment_id = int(active_exp["id"])
        exp_status = str(active_exp.get("status", "created"))

    if exp_status in ("created", "paused"):
        started = client.api(
            f"api/v1/environments/{env_key}/experiments/{experiment_id}/start/",
            method="POST",
        )
        exp_status = str(started.get("status", exp_status))

    exp_detail = client.api(f"api/v1/environments/{env_key}/experiments/{experiment_id}/")
    final_status = str(exp_detail.get("status", exp_status))
    if final_status != "running":
        raise RuntimeError(
            f"Expected experiment {experiment_id} to be running, got {final_status!r}."
        )

    if update_env and env_file.is_file():
        update_env_non_secret_ids(
            env_file,
            {
                "FLAGSMITH_PROJECT_ID": str(project_id),
                "FLAGSMITH_EXPERIMENT_ID": str(experiment_id),
            },
        )

    return {
        "mode": mode,
        "admin_api_url": admin_url,
        "cli_version": cli_version,
        "project_id": project_id,
        "warehouse_type": warehouse_type,
        "warehouse_status": warehouse_status,
        "feature_id": feature_id,
        "feature_name": FEATURE_NAME,
        "variant_option_id": variant_option_id,
        "variant_key": VARIANT_KEY,
        "metric_ids": {
            PRIMARY_EVENT: primary_metric_id,
            GUARDRAIL_EVENT: guardrail_metric_id,
        },
        "experiment_id": experiment_id,
        "experiment_status": final_status,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provision Flagsmith entities for StatGuard.")
    parser.add_argument(
        "--mode",
        choices=("cloud", "sandbox"),
        default=os.environ.get("STATGUARD_MODE", "sandbox"),
        help="Target Flagsmith environment mode (cloud or sandbox)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional explicit path to .env or .env.sandbox",
    )
    parser.add_argument(
        "--no-update-env",
        action="store_true",
        help="Do not write resolved FLAGSMITH_PROJECT_ID/FLAGSMITH_EXPERIMENT_ID to env file",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print JSON summary only",
    )
    args = parser.parse_args(argv)

    if args.env_file is not None:
        env_file = args.env_file
    elif args.mode == "cloud":
        env_file = REPO_ROOT / ".env"
    else:
        sandbox_env = REPO_ROOT / ".env.sandbox"
        env_file = sandbox_env if sandbox_env.is_file() else (REPO_ROOT / ".env")

    try:
        summary = provision(args.mode, env_file, update_env=not args.no_update_env)
    except Exception as exc:
        print(f"[provision_flagsmith] ERROR: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
