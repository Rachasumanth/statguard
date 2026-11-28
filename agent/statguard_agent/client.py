"""Dual-mode Flagsmith client wrapping Flagsmith CLI v2+ and REST APIs."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

DEFAULT_SANDBOX_ADMIN_URL = "http://127.0.0.1:8000"
DEFAULT_CLOUD_ADMIN_URL = "https://api.flagsmith.com"
DEFAULT_SANDBOX_ENV_KEY = "fs_sandbox_client_key"
DEFAULT_SANDBOX_API_KEY = "fs_sandbox_admin_token"

_PLACEHOLDER_PREFIXES = ("your_", "<")


class StatGuardError(Exception):
    """Base error for StatGuard operations."""


class StatGuardConfigError(StatGuardError):
    """Raised when required Flagsmith configuration or credentials are missing."""


class StatGuardApiError(StatGuardError):
    """Raised when Flagsmith REST or CLI requests fail."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class SecretRedactor:
    """Strips secret tokens and auth headers from strings before output or logging."""

    _AUTH_HEADER_RE = re.compile(
        r"((?:Api-Key|Bearer)\s+)[A-Za-z0-9._\-+=]+",
        re.IGNORECASE,
    )
    _SERVER_KEY_RE = re.compile(r"\bser\.[A-Za-z0-9._\-]+")

    def __init__(self, secrets: list[str] | None = None) -> None:
        self._secrets: list[str] = []
        if secrets:
            for s in secrets:
                self.add(s)

    def add(self, value: str | None) -> None:
        if not value:
            return
        cleaned = value.strip()
        if len(cleaned) >= 6 and not cleaned.startswith(_PLACEHOLDER_PREFIXES):
            if cleaned not in self._secrets:
                self._secrets.append(cleaned)
                self._secrets.sort(key=len, reverse=True)

    def redact(self, text: str) -> str:
        result = self._AUTH_HEADER_RE.sub(r"\1<REDACTED>", text)
        result = self._SERVER_KEY_RE.sub("<REDACTED>", result)
        for secret in self._secrets:
            result = result.replace(secret, "<REDACTED>")
        return result


@dataclass
class RefreshResult:
    """Result of calling POST .../experiments/{id}/results/refresh/."""

    refreshed: bool
    rate_limited: bool = False
    retry_after: str | None = None


@dataclass
class FlagsmithConfig:
    """Resolved dual-mode configuration for Flagsmith Admin REST and CLI v2+."""

    mode: str
    admin_api_url: str
    env_key: str
    api_key: str
    project_id: int | None = None
    env_file_loaded: str | None = None
    redactor: SecretRedactor = field(default_factory=SecretRedactor, repr=False)


def host_scoped_var_name(prefix: str, api_url: str) -> str:
    """Return Flagsmith CLI v2+ host-scoped env variable name for non-default URLs."""
    parsed = urlparse(api_url)
    host_port = parsed.netloc or parsed.path
    sanitized = host_port.replace("-", "__").replace(".", "_").replace(":", "_")
    return f"{prefix}_{sanitized}"


def _parse_env_file(path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    if not path.is_file():
        return parsed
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
        parsed[key] = val
    return parsed


def _find_env_file(filename: str, search_roots: list[Path]) -> Path | None:
    seen: set[Path] = set()
    for root in search_roots:
        current = root.resolve()
        for candidate_dir in (current, *current.parents):
            if candidate_dir in seen:
                continue
            seen.add(candidate_dir)
            candidate = candidate_dir / filename
            if candidate.is_file():
                return candidate
            if (candidate_dir / ".git").exists():
                break
    return None


def _normalize_admin_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    for suffix in ("/api/v1", "/api"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
            break
    return cleaned.rstrip("/")


def _is_placeholder(val: str | None) -> bool:
    if not val:
        return True
    stripped = val.strip()
    return not stripped or stripped.startswith(_PLACEHOLDER_PREFIXES)


def load_config(
    *,
    mode: str | None = None,
    env_key: str | None = None,
    repo_root: Path | None = None,
    environ: dict[str, str] | None = None,
) -> FlagsmithConfig:
    """Load dual-mode Flagsmith configuration without mutating os.environ or leaking secrets."""
    base_env = dict(os.environ if environ is None else environ)
    resolved_mode = (mode or base_env.get("STATGUARD_MODE") or "sandbox").strip().lower()
    if resolved_mode not in ("sandbox", "cloud"):
        raise StatGuardConfigError(f"Invalid mode '{resolved_mode}'; expected 'sandbox' or 'cloud'.")

    search_roots = [repo_root] if repo_root is not None else []
    search_roots.append(Path.cwd())

    env_filename = ".env.sandbox" if resolved_mode == "sandbox" else ".env"
    env_path = _find_env_file(env_filename, search_roots)
    file_vars = _parse_env_file(env_path) if env_path else {}

    merged_env = dict(file_vars)
    merged_env.update(base_env)

    redactor = SecretRedactor()
    for key_name, key_val in merged_env.items():
        if any(tok in key_name for tok in ("API_KEY", "SERVER_KEY", "TOKEN", "SECRET")):
            redactor.add(key_val)

    # Determine Admin API URL (never accidentally point Admin calls at edge.api.flagsmith.com)
    raw_admin_url = merged_env.get("FLAGSMITH_ADMIN_API_URL")
    if _is_placeholder(raw_admin_url):
        sdk_url = merged_env.get("FLAGSMITH_API_URL")
        if sdk_url and "edge.api.flagsmith.com" not in sdk_url and not _is_placeholder(sdk_url):
            raw_admin_url = _normalize_admin_url(sdk_url)
        else:
            raw_admin_url = (
                DEFAULT_SANDBOX_ADMIN_URL if resolved_mode == "sandbox" else DEFAULT_CLOUD_ADMIN_URL
            )
    admin_api_url = _normalize_admin_url(raw_admin_url)

    # Resolve environment key
    scoped_env_var = host_scoped_var_name("FLAGSMITH_ENVIRONMENT_KEY", admin_api_url)
    resolved_env_key = env_key
    for candidate_key in (
        "FLAGSMITH_ENVIRONMENT_KEY",
        "FLAGSMITH_CLIENT_KEY",
        "VITE_FLAGSMITH_ENV_KEY",
        scoped_env_var,
    ):
        if resolved_env_key and not _is_placeholder(resolved_env_key):
            break
        resolved_env_key = merged_env.get(candidate_key)

    if _is_placeholder(resolved_env_key):
        if resolved_mode == "sandbox":
            resolved_env_key = DEFAULT_SANDBOX_ENV_KEY
        else:
            raise StatGuardConfigError(
                "Missing environment key for cloud mode. Set FLAGSMITH_ENVIRONMENT_KEY or pass --env-key."
            )

    # Resolve admin API key / access token (host-scoped takes precedence when non-default URL)
    scoped_api_var = host_scoped_var_name("FLAGSMITH_API_KEY", admin_api_url)
    scoped_access_var = host_scoped_var_name("FLAGSMITH_ACCESS_TOKEN", admin_api_url)
    api_candidates = (
        [scoped_api_var, scoped_access_var, "FLAGSMITH_API_KEY", "FLAGSMITH_ACCESS_TOKEN"]
        if admin_api_url != DEFAULT_CLOUD_ADMIN_URL
        else ["FLAGSMITH_API_KEY", "FLAGSMITH_ACCESS_TOKEN", scoped_api_var, scoped_access_var]
    )
    resolved_api_key: str | None = None
    for candidate_key in api_candidates:
        candidate_val = merged_env.get(candidate_key)
        if not _is_placeholder(candidate_val):
            resolved_api_key = candidate_val
            break

    if _is_placeholder(resolved_api_key):
        if resolved_mode == "sandbox":
            resolved_api_key = DEFAULT_SANDBOX_API_KEY
        else:
            raise StatGuardConfigError(
                "Missing FLAGSMITH_API_KEY for cloud mode. Configure .env or export FLAGSMITH_API_KEY."
            )

    assert resolved_env_key is not None
    assert resolved_api_key is not None
    redactor.add(resolved_api_key)

    raw_project_id = merged_env.get("FLAGSMITH_PROJECT_ID")
    project_id = int(raw_project_id) if raw_project_id and raw_project_id.isdigit() else None

    return FlagsmithConfig(
        mode=resolved_mode,
        admin_api_url=admin_api_url,
        env_key=resolved_env_key.strip(),
        api_key=resolved_api_key.strip(),
        project_id=project_id,
        env_file_loaded=str(env_path) if env_path else None,
        redactor=redactor,
    )


class FlagsmithClient:
    """Dual-mode client supporting both Flagsmith CLI v2+ and REST API calls."""

    def __init__(
        self,
        config: FlagsmithConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 20.0,
        cli_executable: str | None = None,
    ) -> None:
        self.config = config
        self._cli_executable = cli_executable or self._discover_cli()
        self._http = httpx.Client(
            base_url=config.admin_api_url,
            timeout=timeout,
            transport=transport,
            headers={
                "Authorization": f"Api-Key {config.api_key}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> FlagsmithClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @staticmethod
    def _discover_cli() -> str | None:
        found = shutil.which("flagsmith")
        if found:
            return found
        local_candidate = Path.home() / ".local" / "bin" / "flagsmith"
        if local_candidate.is_file() and os.access(local_candidate, os.X_OK):
            return str(local_candidate)
        return None

    def _cli_env(self) -> dict[str, str]:
        env = dict(os.environ)
        for key in list(env):
            if key.startswith(("FLAGSMITH_API_KEY", "FLAGSMITH_ACCESS_TOKEN", "FLAGSMITH_ENVIRONMENT_KEY")):
                del env[key]

        env["FLAGSMITH_API_URL"] = self.config.admin_api_url
        env["FLAGSMITH_ENVIRONMENT"] = self.config.env_key

        is_default_host = self.config.admin_api_url == DEFAULT_CLOUD_ADMIN_URL
        use_master_key = "." in self.config.api_key and not self.config.api_key.startswith("ser.")
        if use_master_key:
            key_var = (
                "FLAGSMITH_API_KEY"
                if is_default_host
                else host_scoped_var_name("FLAGSMITH_API_KEY", self.config.admin_api_url)
            )
        else:
            key_var = (
                "FLAGSMITH_ACCESS_TOKEN"
                if is_default_host
                else host_scoped_var_name("FLAGSMITH_ACCESS_TOKEN", self.config.admin_api_url)
            )
        env[key_var] = self.config.api_key

        if not is_default_host:
            scoped_env = host_scoped_var_name("FLAGSMITH_ENVIRONMENT_KEY", self.config.admin_api_url)
            env[scoped_env] = self.config.env_key
        if self.config.project_id is not None:
            env["FLAGSMITH_PROJECT"] = str(self.config.project_id)
        return env

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        allowed_statuses: tuple[int, ...] = (200, 201, 202, 204),
    ) -> httpx.Response:
        normalized_path = "/" + path.lstrip("/")
        try:
            response = self._http.request(
                method,
                normalized_path,
                json=json_body,
                params=params,
            )
        except httpx.HTTPError as exc:
            safe_msg = self.config.redactor.redact(f"{method} {normalized_path} failed: {exc}")
            raise StatGuardApiError(safe_msg) from exc

        if response.status_code not in allowed_statuses:
            body_preview = self.config.redactor.redact(response.text[:400])
            raise StatGuardApiError(
                f"{method} {normalized_path} returned HTTP {response.status_code}: {body_preview}",
                status_code=response.status_code,
            )
        return response

    def cli_api(
        self,
        path: str,
        *,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        jq: str | None = None,
    ) -> Any:
        """Invoke `flagsmith api <path> --json [--jq <expr>]` using Flagsmith CLI v2+."""
        if not self._cli_executable:
            raise StatGuardApiError("Flagsmith CLI v2+ executable ('flagsmith') not found in PATH.")

        cmd = [
            self._cli_executable,
            "api",
            path.lstrip("/"),
            "--api-url",
            self.config.admin_api_url,
            "-X",
            method.upper(),
            "--no-input",
            "--json",
        ]
        if jq:
            cmd.extend(["--jq", jq])
        stdin_text: str | None = None
        if payload is not None:
            cmd.extend(["--input", "-"])
            stdin_text = json.dumps(payload)

        proc = subprocess.run(
            cmd,
            input=stdin_text,
            text=True,
            capture_output=True,
            env=self._cli_env(),
            check=False,
        )
        if proc.returncode != 0:
            err = self.config.redactor.redact((proc.stderr or proc.stdout).strip())
            raise StatGuardApiError(f"flagsmith api {path} failed (exit {proc.returncode}): {err}")

        out = proc.stdout.strip()
        if not out:
            return None
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return out

    def cli_archive_feature(
        self,
        feature_name: str,
        *,
        project_id: int | None = None,
    ) -> bool:
        """Archive a feature using `flagsmith feature update <flag> --archive`."""
        if not self._cli_executable:
            return False

        cmd = [
            self._cli_executable,
            "feature",
            "update",
            feature_name,
            "--archive",
            "--api-url",
            self.config.admin_api_url,
            "--no-input",
            "--yes",
            "--json",
        ]
        target_project = project_id if project_id is not None else self.config.project_id
        if target_project is not None:
            cmd.extend(["-p", str(target_project)])

        proc = subprocess.run(
            cmd,
            text=True,
            capture_output=True,
            env=self._cli_env(),
            check=False,
        )
        return proc.returncode == 0

    def get_environment(self, env_key: str | None = None) -> dict[str, Any]:
        target_env = env_key or self.config.env_key
        resp = self._request("GET", f"/api/v1/environments/{target_env}/")
        return resp.json()

    def get_experiment(self, experiment_id: int, env_key: str | None = None) -> dict[str, Any]:
        target_env = env_key or self.config.env_key
        resp = self._request("GET", f"/api/v1/environments/{target_env}/experiments/{experiment_id}/")
        return resp.json()

    def list_experiment_metrics(self, env_key: str | None = None) -> list[dict[str, Any]]:
        target_env = env_key or self.config.env_key
        resp = self._request("GET", f"/api/v1/environments/{target_env}/experiment-metrics/")
        data = resp.json()
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            return data["results"]
        if isinstance(data, list):
            return data
        return []

    def get_feature(self, project_id: int, feature_id: int) -> dict[str, Any]:
        resp = self._request("GET", f"/api/v1/projects/{project_id}/features/{feature_id}/")
        return resp.json()

    def get_mv_options(self, project_id: int, feature_id: int) -> list[dict[str, Any]]:
        resp = self._request(
            "GET",
            f"/api/v1/projects/{project_id}/features/{feature_id}/mv-options/",
            allowed_statuses=(200, 404),
        )
        if resp.status_code == 404:
            return []
        data = resp.json()
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            return data["results"]
        if isinstance(data, list):
            return data
        return []

    def refresh_results(self, experiment_id: int, env_key: str | None = None) -> RefreshResult:
        """Trigger results refresh, gracefully handling 429 Too Many Requests."""
        target_env = env_key or self.config.env_key
        resp = self._request(
            "POST",
            f"/api/v1/environments/{target_env}/experiments/{experiment_id}/results/refresh/",
            allowed_statuses=(200, 202, 204, 429),
        )
        if resp.status_code == 429:
            return RefreshResult(
                refreshed=False,
                rate_limited=True,
                retry_after=resp.headers.get("Retry-After"),
            )
        return RefreshResult(refreshed=True, rate_limited=False)

    def get_results(self, experiment_id: int, env_key: str | None = None) -> dict[str, Any]:
        target_env = env_key or self.config.env_key
        resp = self._request("GET", f"/api/v1/environments/{target_env}/experiments/{experiment_id}/results/")
        return resp.json()

    def complete_experiment(
        self,
        experiment_id: int,
        rollout_decision: str,
        rollout_variant: int | None = None,
        env_key: str | None = None,
    ) -> dict[str, Any]:
        target_env = env_key or self.config.env_key
        body: dict[str, Any] = {"rollout_decision": rollout_decision}
        if rollout_variant is not None:
            body["rollout_variant"] = rollout_variant
        resp = self._request(
            "POST",
            f"/api/v1/environments/{target_env}/experiments/{experiment_id}/complete/",
            json_body=body,
            allowed_statuses=(200, 201, 202),
        )
        return resp.json() if resp.text.strip() else {"status": "completed", **body}

    def archive_feature(
        self,
        *,
        project_id: int | None,
        feature_id: int | None,
        feature_name: str,
    ) -> tuple[bool, str]:
        """Archive feature via `flagsmith feature update <flag> --archive` with REST PATCH fallback."""
        if self.cli_archive_feature(feature_name, project_id=project_id):
            return True, "cli"

        if project_id is None or feature_id is None:
            raise StatGuardApiError(
                f"Cannot archive feature '{feature_name}': CLI failed/unavailable and project/feature ID missing."
            )

        self._request(
            "PATCH",
            f"/api/v1/projects/{project_id}/features/{feature_id}/",
            json_body={"is_archived": True},
            allowed_statuses=(200, 202),
        )
        return True, "rest_fallback"
