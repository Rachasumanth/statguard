#!/usr/bin/env python3
"""Idempotent Flagsmith Cloud, Self-Hosted OSS & Local Sandbox provisioner via Flagsmith CLI v2+.

Reads `.env` (cloud/oss), `.env.oss` (oss), or `.env.sandbox` (sandbox) without
ever printing or logging secrets, resolves the project ID automatically from
FLAGSMITH_ENVIRONMENT_KEY, verifies/creates warehouse connectivity, creates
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
import urllib.error
import urllib.request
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

VALID_MODES = ("cloud", "oss", "sandbox")
VALID_AUTH_SCHEMES = ("auto", "api-key", "bearer")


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


def _is_placeholder(val: str | None) -> bool:
    if not val:
        return True
    s = val.strip()
    return s in PLACEHOLDER_VALUES or s.startswith(("your_", "<"))


def resolve_mode_and_env_file(
    cli_mode: str | None,
    explicit_env_file: Path | None,
    *,
    repo_root: Path = REPO_ROOT,
) -> tuple[str, Path]:
    """Resolve execution mode and env file with `.env` taking precedence over sandbox fallback."""
    dot_env = repo_root / ".env"
    oss_env = repo_root / ".env.oss"
    sandbox_env = repo_root / ".env.sandbox"

    dot_vars = parse_env_file(dot_env)
    explicit_vars = parse_env_file(explicit_env_file) if explicit_env_file else {}

    resolved_mode = (cli_mode or os.environ.get("STATGUARD_MODE") or "").strip().lower()
    if not resolved_mode:
        resolved_mode = (
            explicit_vars.get("STATGUARD_MODE") or dot_vars.get("STATGUARD_MODE") or ""
        ).strip().lower()

    # WHY: Check explicit env file / `.env` BEFORE `.env.sandbox` so a local sandbox template
    # never silently overrides real Cloud or self-hosted OSS credentials when `--mode` is omitted.
    probe_vars = explicit_vars if explicit_env_file else dot_vars
    if not resolved_mode and probe_vars:
        admin_url = (probe_vars.get("FLAGSMITH_ADMIN_API_URL") or "").strip().rstrip("/")
        api_key = probe_vars.get("FLAGSMITH_API_KEY") or ""
        if admin_url == "https://api.flagsmith.com" or (
            not _is_placeholder(api_key) and not api_key.startswith("fs_sandbox_") and not admin_url
        ):
            resolved_mode = "cloud"
        elif admin_url and "127.0.0.1" not in admin_url and "localhost" not in admin_url:
            resolved_mode = "oss"
        elif not _is_placeholder(api_key) and not api_key.startswith("fs_sandbox_") and admin_url:
            resolved_mode = "oss"

    if not resolved_mode:
        if oss_env.is_file() and not sandbox_env.is_file():
            resolved_mode = "oss"
        else:
            resolved_mode = "sandbox"

    if resolved_mode not in VALID_MODES:
        raise ValueError(f"Unsupported STATGUARD_MODE '{resolved_mode}'; expected cloud, oss, or sandbox.")

    if explicit_env_file is not None:
        return resolved_mode, explicit_env_file
    if resolved_mode == "cloud":
        return resolved_mode, dot_env
    if resolved_mode == "oss":
        return resolved_mode, (oss_env if oss_env.is_file() else dot_env)
    return resolved_mode, (sandbox_env if sandbox_env.is_file() else dot_env)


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


def resolve_auth_header_scheme(
    api_key: str,
    *,
    auth_scheme: str = "auto",
    source_var: str = "FLAGSMITH_API_KEY",
    mode: str = "cloud",
) -> str:
    """Determine HTTP Authorization scheme (`Api-Key` vs `Bearer`) without blind dot-only heuristic."""
    normalized = (auth_scheme or "auto").strip().lower()
    if normalized == "api-key":
        return "Api-Key"
    if normalized == "bearer":
        return "Bearer"
    if "ACCESS_TOKEN" in source_var:
        return "Bearer"
    if mode in ("cloud", "oss") and "API_KEY" in source_var and not api_key.startswith("eyJ"):
        return "Api-Key"
    if "." in api_key and not api_key.startswith(("ser.", "eyJ")):
        return "Api-Key"
    return "Bearer"


class FlagsmithCLIClient:
    """Wrapper around Flagsmith CLI v2+ with OSS non-dotted Api-Key fallback and zero secret leakage."""

    def __init__(
        self,
        *,
        flagsmith_bin: str,
        admin_url: str,
        env_key: str,
        api_key: str | None,
        auth_scheme: str = "auto",
        api_key_source: str = "FLAGSMITH_API_KEY",
        mode: str = "cloud",
    ) -> None:
        self.flagsmith_bin = flagsmith_bin
        self.admin_url = admin_url.rstrip("/")
        self.env_key = env_key
        self.api_key = api_key
        self.mode = mode
        self.project_id: int | None = None
        self.http_scheme = (
            resolve_auth_header_scheme(
                api_key,
                auth_scheme=auth_scheme,
                source_var=api_key_source,
                mode=mode,
            )
            if api_key
            else ""
        )
        # Flagsmith CLI v2.0.0 rejects FLAGSMITH_API_KEY without '.' (ErrNotMasterKey).
        # For non-dotted OSS Api-Key credentials, use direct stdlib HTTP calls with Authorization: Api-Key.
        self.force_direct_http = bool(
            api_key and self.http_scheme == "Api-Key" and ("." not in api_key or api_key.startswith("ser."))
        )

        self.sub_env = dict(os.environ)
        self.sub_env["PATH"] = f"{Path.home() / '.local' / 'bin'}:{self.sub_env.get('PATH', '')}"
        for k in list(self.sub_env):
            if k.startswith("FLAGSMITH_"):
                del self.sub_env[k]

        if api_key and not self.force_direct_http:
            is_default_host = self.admin_url == "https://api.flagsmith.com"
            if self.http_scheme == "Api-Key":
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

    def _http_request(self, path: str, *, method: str = "GET", body: Any | None = None) -> Any:
        url = f"{self.admin_url}/{path.lstrip('/')}"
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self.api_key and self.http_scheme:
            headers["Authorization"] = f"{self.http_scheme} {self.api_key}"
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8").strip()
                if not raw:
                    return {}
                parsed = json.loads(raw)
                return {} if parsed is None else parsed
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"HTTP {method} {path} failed ({err.code}): {detail}") from None

    def run_cli(
        self,
        args: list[str],
        *,
        stdin_json: Any | None = None,
        include_project: bool = False,
        expect_json: bool = True,
    ) -> Any:
        if self.force_direct_http:
            raise RuntimeError("Direct HTTP fallback active for non-dotted Api-Key; use api() path.")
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
            raise RuntimeError(f"CLI command failed ({' '.join(args[:3])}): {err}")
        if not expect_json:
            return proc.stdout.strip()
        raw = proc.stdout.strip()
        if not raw:
            return {}
        parsed = json.loads(raw)
        return {} if parsed is None else parsed

    def api(
        self,
        path: str,
        *,
        method: str = "GET",
        body: Any | None = None,
    ) -> Any:
        if self.force_direct_http:
            return self._http_request(path, method=method, body=body)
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
        val = file_vars.get(key)
        if val is not None and val != "":
            return val
        env_val = os.environ.get(key)
        if env_val is not None and env_val != "":
            return env_val
        return default

    default_admin_url = (
        "https://api.flagsmith.com" if mode == "cloud" else "http://127.0.0.1:8000"
    )
    raw_admin_url = get_cfg("FLAGSMITH_ADMIN_API_URL")
    admin_url = (default_admin_url if _is_placeholder(raw_admin_url) else raw_admin_url).strip().rstrip("/")
    for suffix in ("/api/v1", "/api"):
        if admin_url.endswith(suffix):
            admin_url = admin_url[: -len(suffix)].rstrip("/")
            break

    scoped_env_var = host_scoped_env_var("FLAGSMITH_ENVIRONMENT_KEY", admin_url)
    env_key = ""
    for k in (
        "FLAGSMITH_ENVIRONMENT_KEY",
        "FLAGSMITH_CLIENT_KEY",
        "VITE_FLAGSMITH_ENV_KEY",
        scoped_env_var,
    ):
        cand = get_cfg(k)
        if not _is_placeholder(cand):
            env_key = cand
            break
    if not env_key and mode == "sandbox":
        env_key = "fs_sandbox_client_key"

    if _is_placeholder(env_key):
        raise RuntimeError(
            f"Missing FLAGSMITH_ENVIRONMENT_KEY / FLAGSMITH_CLIENT_KEY in {env_file.name}."
        )

    scoped_api_var = host_scoped_env_var("FLAGSMITH_API_KEY", admin_url)
    scoped_access_var = host_scoped_env_var("FLAGSMITH_ACCESS_TOKEN", admin_url)
    api_candidates = (
        [scoped_api_var, scoped_access_var, "FLAGSMITH_API_KEY", "FLAGSMITH_ACCESS_TOKEN"]
        if admin_url != "https://api.flagsmith.com"
        else ["FLAGSMITH_API_KEY", "FLAGSMITH_ACCESS_TOKEN", scoped_api_var, scoped_access_var]
    )
    api_key = ""
    api_key_source = "FLAGSMITH_API_KEY"
    for k in api_candidates:
        cand = get_cfg(k)
        if not _is_placeholder(cand):
            api_key = cand
            api_key_source = k
            break
    if not api_key and mode == "sandbox":
        api_key = "fs_sandbox_admin_token"

    auth_scheme = get_cfg("FLAGSMITH_AUTH_SCHEME", "auto").strip().lower()
    if auth_scheme not in VALID_AUTH_SCHEMES:
        raise RuntimeError(
            f"Invalid FLAGSMITH_AUTH_SCHEME={auth_scheme!r}; expected auto, api-key, or bearer."
        )

    flagsmith_bin = resolve_flagsmith_bin()
    cli_version = check_cli_version(flagsmith_bin)

    if mode in ("cloud", "oss") and not api_key and not _has_cli_oauth_session(flagsmith_bin, admin_url):
        raise RuntimeError(
            f"Missing {mode.upper()} Admin credentials: set FLAGSMITH_API_KEY in {env_file.name} or run 'flagsmith login'."
        )

    client = FlagsmithCLIClient(
        flagsmith_bin=flagsmith_bin,
        admin_url=admin_url,
        env_key=env_key,
        api_key=api_key or None,
        auth_scheme=auth_scheme,
        api_key_source=api_key_source,
        mode=mode,
    )

    # 1. Auto-resolve project ID from environment key (supports both scalar ID and nested object)
    env_info = client.api(f"api/v1/environments/{env_key}/")
    raw_project = env_info.get("project")
    project_id = int(raw_project["id"] if isinstance(raw_project, dict) else raw_project)
    client.project_id = project_id

    # 2. Verify warehouse connection (and auto-wire Postgres Flagsmith warehouse on OSS if missing)
    warehouses = _extract_list(client.api(f"api/v1/environments/{env_key}/warehouse-connections/"))
    if not warehouses and mode == "oss":
        created_wh = client.api(
            f"api/v1/environments/{env_key}/warehouse-connections/",
            method="POST",
            body={
                "warehouse_type": "postgres",
                "name": "Flagsmith Postgres Warehouse",
                "config": {"source": "flagsmith_database"},
            },
        )
        warehouses = [created_wh] if isinstance(created_wh, dict) else []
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

    # 3. Idempotently create feature + keyed variant
    # WHY: Never pass `--variants` on `feature create`; Flagsmith requires explicit `--key <key>`
    # on `feature variant add` (weight 0 so the 50/50 split lives solely on experiment_rollout)
    # for `$flag_exposure` events to attribute conversions accurately.
    features = _extract_list(client.api(f"api/v1/projects/{project_id}/features/?is_archived=false"))
    feature = next((f for f in features if f.get("name") == FEATURE_NAME), None)
    if feature is None:
        if client.force_direct_http:
            client.api(
                f"api/v1/projects/{project_id}/features/",
                method="POST",
                body={
                    "name": FEATURE_NAME,
                    "initial_value": CONTROL_VALUE,
                    "default_enabled": True,
                    "description": "Controls workspace onboarding mode (blank_canvas vs preloaded_starter)",
                },
            )
        else:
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
        if client.force_direct_http:
            client.api(
                f"api/v1/projects/{project_id}/features/{feature_id}/mv-options/",
                method="POST",
                body={
                    "type": "unicode",
                    "string_value": VARIANT_VALUE,
                    "key": VARIANT_KEY,
                    "default_percentage_allocation": 0,
                },
            )
        else:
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
        "Visitor executes their first valid spec run in StatGuard API Contract Bench",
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
        "auth_scheme": client.http_scheme or "oauth",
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
        choices=VALID_MODES,
        default=None,
        help="Target Flagsmith environment mode (cloud, oss, or sandbox; defaults to STATGUARD_MODE in env or .env)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional explicit path to .env, .env.oss, or .env.sandbox",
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

    try:
        resolved_mode, env_file = resolve_mode_and_env_file(args.mode, args.env_file)
        summary = provision(resolved_mode, env_file, update_env=not args.no_update_env)
    except Exception as exc:
        print(f"[provision_flagsmith] ERROR: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
