"""Multi-mode Flagsmith client wrapping Flagsmith CLI v2+ and REST APIs (Cloud, OSS, Sandbox).

WHY this architecture exists:
- **Dual-mode + OSS parity**: Supports Flagsmith Cloud (`api.flagsmith.com`), self-hosted
  OSS (`.env.oss` / non-dotted `Api-Key` tokens), and the local deterministic Sandbox
  (`.env.sandbox`) without ever pointing Admin calls at the Edge SDK host.
- **Flagsmith CLI v2+ quirks handled safely**:
  1. CLI v2+ requires a `.` in `FLAGSMITH_API_KEY` for master keys, so non-dotted OSS/sandbox
     tokens are passed via host-scoped `FLAGSMITH_ACCESS_TOKEN_<host>` to CLI while REST uses
     `Authorization: Api-Key ...` unless OAuth/JWT `Bearer` is detected.
  2. `flagsmith feature update --archive` can exit 0 while returning `is_archived: null`, so
     `archive_feature()` verifies readback via GET and falls back to REST PATCH if needed.
  3. `/results/refresh/` enforces a 5-minute cooldown (HTTP 429); StatGuard surfaces a
     warning and evaluates the cached `/results/` snapshot instead of failing.
"""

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
DEFAULT_OSS_ADMIN_URL = "http://localhost:8000"

DEFAULT_SANDBOX_SDK_URL = "http://127.0.0.1:8000/api/v1/"
DEFAULT_CLOUD_SDK_URL = "https://edge.api.flagsmith.com/api/v1/"

DEFAULT_SANDBOX_ENV_KEY = "fs_sandbox_client_key"
DEFAULT_SANDBOX_API_KEY = "fs_sandbox_admin_token"

VALID_MODES = ("sandbox", "cloud", "oss")
VALID_AUTH_SCHEMES = ("auto", "api-key", "bearer")

_PLACEHOLDER_PREFIXES = ("your_", "<")
_SANDBOX_DEFAULT_KEYS = frozenset({DEFAULT_SANDBOX_ENV_KEY, DEFAULT_SANDBOX_API_KEY, "ser.fs_sandbox_server_key"})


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
    """Resolved configuration for Flagsmith Admin REST and CLI v2+."""

    mode: str
    admin_api_url: str
    env_key: str
    api_key: str
    auth_scheme: str = "api-key"
    auth_source: str = "env"
    sdk_api_url: str = DEFAULT_SANDBOX_SDK_URL
    project_id: int | None = None
    experiment_id: int | None = None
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


def _normalize_sdk_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    if not cleaned.endswith("/api/v1"):
        cleaned = f"{cleaned}/api/v1"
    return f"{cleaned}/"


def _is_placeholder(val: str | None) -> bool:
    if not val:
        return True
    stripped = val.strip()
    return not stripped or stripped.startswith(_PLACEHOLDER_PREFIXES)


def _is_non_sandbox_value(val: str | None) -> bool:
    return not _is_placeholder(val) and (val or "").strip() not in _SANDBOX_DEFAULT_KEYS


def _is_local_sandbox_url(url: str | None) -> bool:
    if _is_placeholder(url):
        return False
    norm = _normalize_admin_url(url or "")
    return norm in ("http://127.0.0.1:8000", "http://localhost:8000")


def _looks_like_jwt(token: str) -> bool:
    parts = token.strip().split(".")
    return len(parts) == 3 and parts[0].startswith("eyJ") and all(parts)


def _strip_auth_prefix(raw_token: str) -> tuple[str, str | None]:
    stripped = raw_token.strip()
    lowered = stripped.lower()
    if lowered.startswith("bearer "):
        return stripped[7:].strip(), "bearer"
    if lowered.startswith("api-key "):
        return stripped[8:].strip(), "api-key"
    return stripped, None


def _extract_token_from_record(record: Any) -> tuple[str | None, str | None]:
    if isinstance(record, str) and not _is_placeholder(record):
        return record.strip(), None
    if not isinstance(record, dict):
        return None, None
    kind_raw = str(record.get("kind") or record.get("token_type") or record.get("auth_type") or "").lower()
    scheme_hint: str | None = None
    if "bearer" in kind_raw or "oauth" in kind_raw:
        scheme_hint = "bearer"
    elif "api" in kind_raw:
        scheme_hint = "api-key"
    for field_name in ("access_token", "token", "api_key", "key"):
        val = record.get(field_name)
        if isinstance(val, str) and not _is_placeholder(val):
            if field_name == "access_token" and scheme_hint is None:
                scheme_hint = "bearer"
            elif field_name == "api_key" and scheme_hint is None:
                scheme_hint = "api-key"
            return val.strip(), scheme_hint
    return None, None


def _load_cli_login_token(admin_api_url: str, base_env: dict[str, str]) -> tuple[str, str | None, str] | None:
    """Attempt to read OAuth/CLI credentials saved by `flagsmith login` without leaking host config into empty envs."""
    has_home_hint = any(
        k in base_env and base_env[k].strip()
        for k in ("HOME", "XDG_CONFIG_HOME", "FLAGSMITH_TOKEN_FILE", "FLAGSMITH_ACCESS_TOKEN_FILE")
    )
    if not has_home_hint:
        return None

    candidate_files: list[Path] = []
    for env_path_key in ("FLAGSMITH_TOKEN_FILE", "FLAGSMITH_ACCESS_TOKEN_FILE"):
        raw = base_env.get(env_path_key, "").strip()
        if raw:
            candidate_files.append(Path(raw))

    xdg_cfg = base_env.get("XDG_CONFIG_HOME", "").strip()
    home_dir = Path(base_env["HOME"]) if base_env.get("HOME", "").strip() else None
    config_roots: list[Path] = []
    if xdg_cfg:
        config_roots.append(Path(xdg_cfg) / "flagsmith")
    if home_dir is not None:
        config_roots.extend(
            [
                home_dir / ".config" / "flagsmith",
                home_dir / ".flagsmith",
                home_dir / "Library" / "Application Support" / "flagsmith",
            ]
        )

    for root in config_roots:
        for fname in ("credentials.json", "auth.json", "tokens.json"):
            candidate_files.append(root / fname)

    norm_admin = _normalize_admin_url(admin_api_url)
    host_only = urlparse(norm_admin).netloc

    for path in candidate_files:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            containers: list[dict[str, Any]] = [data]
            if isinstance(data.get("credentials"), dict):
                containers.insert(0, data["credentials"])
            if isinstance(data.get("instances"), dict):
                containers.insert(0, data["instances"])
            for container in containers:
                for key_variant in (norm_admin, f"{norm_admin}/", host_only):
                    if key_variant and key_variant in container:
                        tok, scheme = _extract_token_from_record(container[key_variant])
                        if tok:
                            return tok, scheme, "oauth_file"
            tok, scheme = _extract_token_from_record(data)
            if tok:
                return tok, scheme, "oauth_file"

    # Optional `flagsmith auth token` CLI fallback when PATH is configured
    path_val = base_env.get("PATH", "")
    cli_bin = shutil.which("flagsmith", path=path_val) if path_val else None
    if cli_bin:
        try:
            proc = subprocess.run(
                [cli_bin, "auth", "token", "--api-url", norm_admin, "--no-input"],
                env=base_env,
                text=True,
                capture_output=True,
                timeout=3.0,
                check=False,
            )
            if proc.returncode == 0:
                tok_out = proc.stdout.strip().splitlines()[-1].strip() if proc.stdout.strip() else ""
                if tok_out and not _is_placeholder(tok_out):
                    return tok_out, "bearer", "cli_auth"
        except (OSError, subprocess.SubprocessError):
            pass

    return None


def _resolve_mode(
    *,
    explicit_mode: str | None,
    base_env: dict[str, str],
    dotenv_vars: dict[str, str],
    oss_vars: dict[str, str] | None = None,
) -> str:
    if explicit_mode is not None:
        resolved = explicit_mode.strip().lower()
        if resolved not in VALID_MODES:
            raise StatGuardConfigError(
                f"Invalid mode '{resolved}'; expected one of {', '.join(VALID_MODES)}."
            )
        return resolved

    env_mode = base_env.get("STATGUARD_MODE", "").strip().lower()
    if env_mode:
        if env_mode not in VALID_MODES:
            raise StatGuardConfigError(
                f"Invalid STATGUARD_MODE '{env_mode}'; expected one of {', '.join(VALID_MODES)}."
            )
        return env_mode

    dotenv_mode = dotenv_vars.get("STATGUARD_MODE", "").strip().lower()
    if dotenv_mode:
        if dotenv_mode not in VALID_MODES:
            raise StatGuardConfigError(
                f"Invalid STATGUARD_MODE '{dotenv_mode}' in .env; expected one of {', '.join(VALID_MODES)}."
            )
        return dotenv_mode

    # Auto-detect from .env / process env before checking .env.oss or defaulting to sandbox
    merged_probe = {**dotenv_vars, **base_env}
    admin_hint = merged_probe.get("FLAGSMITH_ADMIN_API_URL")
    sdk_hint = merged_probe.get("FLAGSMITH_API_URL")

    has_non_sandbox_key = any(
        _is_non_sandbox_value(merged_probe.get(k))
        for k in (
            "FLAGSMITH_API_KEY",
            "FLAGSMITH_ACCESS_TOKEN",
            "FLAGSMITH_ENVIRONMENT_KEY",
            "FLAGSMITH_CLIENT_KEY",
            "VITE_FLAGSMITH_ENV_KEY",
        )
    )

    if not _is_placeholder(admin_hint):
        norm_admin = _normalize_admin_url(admin_hint or "")
        if "flagsmith.com" in norm_admin:
            return "cloud"
        if not _is_local_sandbox_url(norm_admin) or has_non_sandbox_key:
            return "oss"

    if not _is_placeholder(sdk_hint):
        if "flagsmith.com" in (sdk_hint or ""):
            return "cloud"
        if not _is_local_sandbox_url(sdk_hint) or has_non_sandbox_key:
            return "oss"

    if has_non_sandbox_key:
        return "cloud"

    if oss_vars:
        oss_mode = oss_vars.get("STATGUARD_MODE", "").strip().lower()
        if oss_mode == "oss" or any(
            _is_non_sandbox_value(oss_vars.get(k))
            for k in ("FLAGSMITH_API_KEY", "FLAGSMITH_ACCESS_TOKEN", "FLAGSMITH_ENVIRONMENT_KEY")
        ):
            return "oss"

    return "sandbox"


def load_config(
    *,
    mode: str | None = None,
    env_key: str | None = None,
    repo_root: Path | None = None,
    environ: dict[str, str] | None = None,
) -> FlagsmithConfig:
    """Load multi-mode Flagsmith config (Cloud, OSS, or Sandbox) without mutating os.environ."""
    base_env = dict(os.environ if environ is None else environ)
    search_roots = [repo_root] if repo_root is not None else [Path.cwd()]

    dotenv_path = _find_env_file(".env", search_roots)
    oss_path = _find_env_file(".env.oss", search_roots)
    sandbox_path = _find_env_file(".env.sandbox", search_roots)
    dotenv_vars = _parse_env_file(dotenv_path) if dotenv_path else {}
    oss_vars = _parse_env_file(oss_path) if oss_path else {}

    resolved_mode = _resolve_mode(
        explicit_mode=mode,
        base_env=base_env,
        dotenv_vars=dotenv_vars,
        oss_vars=oss_vars,
    )

    if resolved_mode == "sandbox":
        env_path = sandbox_path
        file_vars = _parse_env_file(env_path) if env_path else {}
    elif resolved_mode == "oss":
        # Prefer .env.oss when present unless .env explicitly sets STATGUARD_MODE=oss.
        if oss_path is not None and dotenv_vars.get("STATGUARD_MODE", "").strip().lower() != "oss":
            env_path = oss_path
            file_vars = oss_vars
        else:
            env_path = dotenv_path
            file_vars = {**oss_vars, **dotenv_vars} if oss_vars else dotenv_vars
    else:
        env_path = dotenv_path
        file_vars = dotenv_vars

    merged_env = dict(file_vars)
    merged_env.update(base_env)

    redactor = SecretRedactor()
    for key_name, key_val in merged_env.items():
        if any(tok in key_name for tok in ("API_KEY", "SERVER_KEY", "TOKEN", "SECRET")):
            redactor.add(key_val)

    # Determine Admin API URL (never accidentally point Admin calls at edge.api.flagsmith.com)
    raw_admin_url = merged_env.get("FLAGSMITH_ADMIN_API_URL")
    sdk_url_raw = merged_env.get("FLAGSMITH_API_URL") or merged_env.get("VITE_FLAGSMITH_API_URL")
    if _is_placeholder(raw_admin_url):
        if sdk_url_raw and "edge.api.flagsmith.com" not in sdk_url_raw and not _is_placeholder(sdk_url_raw):
            raw_admin_url = _normalize_admin_url(sdk_url_raw)
        elif resolved_mode == "cloud":
            raw_admin_url = DEFAULT_CLOUD_ADMIN_URL
        elif resolved_mode == "oss":
            raw_admin_url = DEFAULT_OSS_ADMIN_URL
        else:
            raw_admin_url = DEFAULT_SANDBOX_ADMIN_URL
    admin_api_url = _normalize_admin_url(raw_admin_url)

    # Determine SDK API URL for preflight doctor checks
    if not _is_placeholder(sdk_url_raw):
        sdk_api_url = _normalize_sdk_url(sdk_url_raw or "")
    elif resolved_mode == "cloud":
        sdk_api_url = DEFAULT_CLOUD_SDK_URL
    else:
        sdk_api_url = _normalize_sdk_url(admin_api_url)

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
                f"Missing environment key for {resolved_mode} mode. Set FLAGSMITH_ENVIRONMENT_KEY or pass --env-key."
            )

    raw_scheme = (merged_env.get("FLAGSMITH_AUTH_SCHEME") or "auto").strip().lower().replace("_", "-")
    if raw_scheme == "apikey":
        raw_scheme = "api-key"
    if raw_scheme not in VALID_AUTH_SCHEMES:
        raise StatGuardConfigError(
            f"Invalid FLAGSMITH_AUTH_SCHEME '{raw_scheme}'; expected one of {', '.join(VALID_AUTH_SCHEMES)}."
        )

    # Resolve admin API key / OAuth access token + explicit auth scheme.
    # Process `environ` (`base_env`) takes precedence over file vars when choosing between
    # `FLAGSMITH_API_KEY` and `FLAGSMITH_ACCESS_TOKEN`; when `FLAGSMITH_AUTH_SCHEME=bearer`,
    # access tokens take precedence over API keys.
    scoped_api_var = host_scoped_var_name("FLAGSMITH_API_KEY", admin_api_url)
    scoped_access_var = host_scoped_var_name("FLAGSMITH_ACCESS_TOKEN", admin_api_url)
    if raw_scheme == "bearer":
        ordered_vars = (
            [(scoped_access_var, "access_token_var"), ("FLAGSMITH_ACCESS_TOKEN", "access_token_var"),
             (scoped_api_var, "api_key_var"), ("FLAGSMITH_API_KEY", "api_key_var")]
            if admin_api_url != DEFAULT_CLOUD_ADMIN_URL
            else [("FLAGSMITH_ACCESS_TOKEN", "access_token_var"), (scoped_access_var, "access_token_var"),
                  ("FLAGSMITH_API_KEY", "api_key_var"), (scoped_api_var, "api_key_var")]
        )
    else:
        ordered_vars = (
            [(scoped_api_var, "api_key_var"), (scoped_access_var, "access_token_var"),
             ("FLAGSMITH_API_KEY", "api_key_var"), ("FLAGSMITH_ACCESS_TOKEN", "access_token_var")]
            if admin_api_url != DEFAULT_CLOUD_ADMIN_URL
            else [("FLAGSMITH_API_KEY", "api_key_var"), ("FLAGSMITH_ACCESS_TOKEN", "access_token_var"),
                  (scoped_api_var, "api_key_var"), (scoped_access_var, "access_token_var")]
        )

    resolved_api_key: str | None = None
    token_origin = "env"
    file_scheme_hint: str | None = None
    for env_source in (base_env, file_vars):
        for candidate_key, origin in ordered_vars:
            candidate_val = env_source.get(candidate_key)
            if not _is_placeholder(candidate_val):
                resolved_api_key = candidate_val
                token_origin = origin
                break
        if resolved_api_key is not None:
            break

    if _is_placeholder(resolved_api_key):
        if resolved_mode == "sandbox":
            resolved_api_key = DEFAULT_SANDBOX_API_KEY
            token_origin = "sandbox_default"
        else:
            cli_tok = _load_cli_login_token(admin_api_url, base_env)
            if cli_tok is not None:
                resolved_api_key, file_scheme_hint, token_origin = cli_tok
            else:
                raise StatGuardConfigError(
                    f"Missing FLAGSMITH_API_KEY / FLAGSMITH_ACCESS_TOKEN for {resolved_mode} mode. "
                    "Configure .env, export credentials, or run `flagsmith login`."
                )

    assert resolved_env_key is not None
    assert resolved_api_key is not None
    clean_api_key, explicit_prefix_scheme = _strip_auth_prefix(resolved_api_key)

    if raw_scheme in ("api-key", "bearer"):
        auth_scheme = raw_scheme
    elif explicit_prefix_scheme is not None:
        auth_scheme = explicit_prefix_scheme
    elif file_scheme_hint in ("api-key", "bearer"):
        auth_scheme = file_scheme_hint
    elif token_origin in ("oauth_file", "cli_auth", "access_token_var"):
        auth_scheme = "bearer"
    elif _looks_like_jwt(clean_api_key):
        auth_scheme = "bearer"
    else:
        # FLAGSMITH_API_KEY (including non-dotted OSS tokens!) uses `Api-Key` rather than assuming '.'
        auth_scheme = "api-key"

    redactor.add(clean_api_key)

    raw_project_id = (merged_env.get("FLAGSMITH_PROJECT_ID") or "").strip()
    project_id = int(raw_project_id) if raw_project_id.isdigit() else None
    raw_exp_id = (merged_env.get("FLAGSMITH_EXPERIMENT_ID") or "").strip()
    experiment_id = int(raw_exp_id) if raw_exp_id.isdigit() else None

    return FlagsmithConfig(
        mode=resolved_mode,
        admin_api_url=admin_api_url,
        env_key=resolved_env_key.strip(),
        api_key=clean_api_key,
        auth_scheme=auth_scheme,
        auth_source=token_origin,
        sdk_api_url=sdk_api_url,
        project_id=project_id,
        experiment_id=experiment_id,
        env_file_loaded=str(env_path) if env_path else None,
        redactor=redactor,
    )


class FlagsmithClient:
    """Multi-mode client supporting Flagsmith CLI v2+ and REST APIs (Cloud, OSS, Sandbox)."""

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
        self._transport = transport
        self._timeout = timeout
        auth_prefix = "Bearer" if config.auth_scheme == "bearer" else "Api-Key"
        self._http = httpx.Client(
            base_url=config.admin_api_url,
            timeout=timeout,
            transport=transport,
            headers={
                "Authorization": f"{auth_prefix} {config.api_key}",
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
            if key.startswith(
                ("FLAGSMITH_API_KEY", "FLAGSMITH_ACCESS_TOKEN", "FLAGSMITH_ENVIRONMENT_KEY", "FLAGSMITH_PROJECT")
            ):
                del env[key]

        env["FLAGSMITH_API_URL"] = self.config.admin_api_url
        env["FLAGSMITH_ENVIRONMENT"] = self.config.env_key

        is_default_host = self.config.admin_api_url == DEFAULT_CLOUD_ADMIN_URL
        # Flagsmith CLI v2 requires '.' in FLAGSMITH_API_KEY; sandbox default & OAuth tokens map to FLAGSMITH_ACCESS_TOKEN.
        use_master_var = (
            self.config.auth_scheme == "api-key"
            and "." in self.config.api_key
            and not self.config.api_key.startswith("ser.")
        )
        use_access_var = (
            self.config.auth_scheme == "bearer"
            or (self.config.mode == "sandbox" and not use_master_var)
        )
        if use_master_var or (self.config.auth_scheme == "api-key" and not use_access_var):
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

    def _decode_json(self, response: httpx.Response, context: str) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            preview = self.config.redactor.redact(response.text[:200])
            raise StatGuardApiError(
                f"{context} returned invalid JSON (HTTP {response.status_code}): {preview}",
                status_code=response.status_code,
            ) from exc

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

        try:
            proc = subprocess.run(
                cmd,
                input=stdin_text,
                text=True,
                capture_output=True,
                env=self._cli_env(),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise StatGuardApiError(f"flagsmith api {path} timed out") from exc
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

        try:
            proc = subprocess.run(
                cmd,
                text=True,
                capture_output=True,
                env=self._cli_env(),
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if proc.returncode != 0:
            return False
        # Flagsmith v2 prints '✓ Updated feature ...' on stderr, but guard against 'Error:' exiting 0.
        if "error:" in (proc.stderr or "").lower():
            return False
        return True

    def get_environment(self, env_key: str | None = None) -> dict[str, Any]:
        target_env = env_key or self.config.env_key
        resp = self._request("GET", f"/api/v1/environments/{target_env}/")
        return self._decode_json(resp, f"GET /api/v1/environments/{target_env}/")

    def list_experiments(self, env_key: str | None = None) -> list[dict[str, Any]]:
        target_env = env_key or self.config.env_key
        resp = self._request("GET", f"/api/v1/environments/{target_env}/experiments/")
        data = self._decode_json(resp, f"GET /api/v1/environments/{target_env}/experiments/")
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            return data["results"]
        if isinstance(data, list):
            return data
        return []

    def get_experiment(self, experiment_id: int, env_key: str | None = None) -> dict[str, Any]:
        target_env = env_key or self.config.env_key
        resp = self._request("GET", f"/api/v1/environments/{target_env}/experiments/{experiment_id}/")
        return self._decode_json(resp, f"GET /api/v1/environments/{target_env}/experiments/{experiment_id}/")

    def list_experiment_metrics(self, env_key: str | None = None) -> list[dict[str, Any]]:
        target_env = env_key or self.config.env_key
        resp = self._request("GET", f"/api/v1/environments/{target_env}/experiment-metrics/")
        data = self._decode_json(resp, f"GET /api/v1/environments/{target_env}/experiment-metrics/")
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            return data["results"]
        if isinstance(data, list):
            return data
        return []

    def list_warehouse_connections(self, env_key: str | None = None) -> list[dict[str, Any]]:
        target_env = env_key or self.config.env_key
        resp = self._request(
            "GET",
            f"/api/v1/environments/{target_env}/warehouse-connections/",
            allowed_statuses=(200, 404),
        )
        if resp.status_code == 404:
            return []
        data = self._decode_json(resp, f"GET /api/v1/environments/{target_env}/warehouse-connections/")
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            return data["results"]
        if isinstance(data, list):
            return data
        return []

    def get_feature(self, project_id: int, feature_id: int) -> dict[str, Any]:
        resp = self._request("GET", f"/api/v1/projects/{project_id}/features/{feature_id}/")
        return self._decode_json(resp, f"GET /api/v1/projects/{project_id}/features/{feature_id}/")

    def list_feature_states(self, env_id: int, feature_id: int) -> list[dict[str, Any]]:
        resp = self._request(
            "GET",
            "/api/v1/features/featurestates/",
            params={"environment": env_id, "feature": feature_id},
            allowed_statuses=(200, 404),
        )
        if resp.status_code == 404:
            return []
        data = self._decode_json(resp, "GET /api/v1/features/featurestates/")
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            return data["results"]
        if isinstance(data, list):
            return data
        return []

    def get_mv_options(self, project_id: int, feature_id: int) -> list[dict[str, Any]]:
        resp = self._request(
            "GET",
            f"/api/v1/projects/{project_id}/features/{feature_id}/mv-options/",
            allowed_statuses=(200, 404),
        )
        if resp.status_code == 404:
            return []
        data = self._decode_json(resp, f"GET /api/v1/projects/{project_id}/features/{feature_id}/mv-options/")
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            return data["results"]
        if isinstance(data, list):
            return data
        return []

    def get_sdk_flags(self, env_key: str | None = None) -> list[dict[str, Any]]:
        """Query the Flagsmith SDK `/api/v1/flags/` endpoint using `X-Environment-Key`."""
        target_env = env_key or self.config.env_key
        headers = {"X-Environment-Key": target_env, "Accept": "application/json"}
        if self._transport is not None:
            resp = self._http.get("/api/v1/flags/", headers=headers)
        else:
            sdk_base = self.config.sdk_api_url.rstrip("/")
            flags_url = f"{sdk_base}/flags/" if sdk_base.endswith("/api/v1") else f"{sdk_base}/api/v1/flags/"
            try:
                resp = httpx.get(flags_url, headers=headers, timeout=self._timeout)
            except httpx.HTTPError as exc:
                safe_msg = self.config.redactor.redact(f"GET {flags_url} failed: {exc}")
                raise StatGuardApiError(safe_msg) from exc

        if resp.status_code != 200:
            body_preview = self.config.redactor.redact(resp.text[:300])
            raise StatGuardApiError(
                f"GET /api/v1/flags/ returned HTTP {resp.status_code}: {body_preview}",
                status_code=resp.status_code,
            )
        data = self._decode_json(resp, "GET /api/v1/flags/")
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
        data = self._decode_json(resp, f"GET /api/v1/environments/{target_env}/experiments/{experiment_id}/results/")
        return data if isinstance(data, dict) else {"results": None}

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
            # Verify readback when possible since Flagsmith CLI v2 emits `is_archived: null`.
            verified_archived = True
            if project_id is not None and feature_id is not None:
                try:
                    feat = self.get_feature(project_id, feature_id)
                    if feat.get("is_archived") is False:
                        verified_archived = False
                except StatGuardApiError:
                    verified_archived = True
            if verified_archived:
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
