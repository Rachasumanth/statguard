"""Secret redaction and scanning utilities for StatGuard verification & proof artifacts."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

SENSITIVE_ENV_KEYS = (
    "FLAGSMITH_API_KEY",
    "FLAGSMITH_SERVER_KEY",
    "FLAGSMITH_CLIENT_KEY",
    "FLAGSMITH_ENVIRONMENT_KEY",
    "VITE_FLAGSMITH_ENV_KEY",
    "ELEVENLABS_API_KEY",
    "GH_TOKEN",
    "GITHUB_TOKEN",
)

# Non-secret contract placeholders explicitly allowed in docs/templates/CONTRACTS.md
ALLOWED_CONTRACT_LITERALS = frozenset(
    {
        "<REDACTED>",
        "your_client_side_environment_key",
        "your_organisation_api_token",
        "ser.your_server_side_environment_key_optional",
        "fs_sandbox_admin_token",
        "fs_sandbox_client_key",
        "ser.fs_sandbox_server_key",
        "your_api_key",
        "example_key",
        "changeme",
    }
)

# Regex rules applied when sanitizing content written to proof/
REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(Authorization\s*:\s*(?:Api-Key|Bearer|Token)\s+)([^\s\"']+)", re.IGNORECASE),
        r"\1<REDACTED>",
    ),
    (
        re.compile(r"(xi-api-key\s*:\s*)([^\s\"']+)", re.IGNORECASE),
        r"\1<REDACTED>",
    ),
    (
        re.compile(
            r"((?:ELEVENLABS_API_KEY|FLAGSMITH_API_KEY(?:_[A-Za-z0-9_]+)?|FLAGSMITH_SERVER_KEY|GH_TOKEN|GITHUB_TOKEN)\s*[=:]\s*[\"']?)([^\s\"'\n]+)"
        ),
        r"\1<REDACTED>",
    ),
    (
        re.compile(
            r"((?:FLAGSMITH_CLIENT_KEY|FLAGSMITH_ENVIRONMENT_KEY|VITE_FLAGSMITH_ENV_KEY)\s*[=:]\s*[\"']?)(?!fs_sandbox_client_key\b|your_|<REDACTED>)([^\s\"'\n]+)"
        ),
        r"\1<REDACTED>",
    ),
    (
        re.compile(r"\bser\.[A-Za-z0-9._-]{6,}"),
        "ser.<REDACTED>",
    ),
    (
        re.compile(r"\bsk_[a-f0-9]{20,}"),
        "sk_<REDACTED>",
    ),
    (
        re.compile(r"\bzLTQcpco[A-Za-z0-9._-]*"),
        "<REDACTED>",
    ),
    (
        re.compile(r"\bfs_(?!sandbox_)[A-Za-z0-9._-]{6,}"),
        "fs_<REDACTED>",
    ),
    (
        re.compile(r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}"),
        "<REDACTED_GH_TOKEN>",
    ),
    (
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
        "<REDACTED_GH_TOKEN>",
    ),
)

# Regex rules used when auditing files/git history for leaked real secrets
AUDIT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("server_key", re.compile(r"\bser\.[A-Za-z0-9._-]{12,}")),
    ("elevenlabs_key", re.compile(r"\bsk_[a-f0-9]{20,}")),
    ("live_org_prefix", re.compile(r"\bzLTQcpco[A-Za-z0-9._-]*")),
    ("non_sandbox_fs_key", re.compile(r"\bfs_(?!sandbox_)[A-Za-z0-9._-]{10,}")),
    (
        "unredacted_auth_header",
        re.compile(
            r"(?:Authorization\s*:\s*(?:Api-Key|Bearer)|xi-api-key\s*:)\s*(?!<REDACTED>|\$\{?|\<|token\b|your_)[A-Za-z0-9._-]{12,}",
            re.IGNORECASE,
        ),
    ),
    (
        "unredacted_api_key_assignment",
        re.compile(
            r"(?:ELEVENLABS_API_KEY|FLAGSMITH_API_KEY|FLAGSMITH_SERVER_KEY)\s*=\s*[\"']?(?!your_|<REDACTED>|fs_sandbox_admin_token|ser\.your_|ser\.fs_sandbox_server_key|\$\{?)[A-Za-z0-9._-]{12,}"
        ),
    ),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}")),
)


ALLOWED_TEST_MOCK_LITERALS = frozenset(
    {
        "secret_org_token_xyz",
        "ser.server_secret_abc123",
        "my_bearer_token_123",
    }
)


@dataclass(frozen=True)
class SecretFinding:
    location: str
    rule: str
    preview: str


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if val:
            values[key] = val
    return values


def collect_known_secrets(repo_root: Path | None = None) -> list[str]:
    """Collect real secret values from .env and process env without ever logging them."""
    candidates: set[str] = set()
    sources: list[dict[str, str]] = [dict(os.environ)]
    if repo_root is not None:
        sources.append(_parse_env_file(repo_root / ".env"))

    for mapping in sources:
        for key, val in mapping.items():
            is_sensitive = key in SENSITIVE_ENV_KEYS or key.startswith("FLAGSMITH_API_KEY_")
            if not is_sensitive:
                continue
            if not val or len(val) < 8:
                continue
            if val in ALLOWED_CONTRACT_LITERALS:
                continue
            if val.startswith(("http://", "https://", "your_", "<")):
                continue
            candidates.add(val)

    return sorted(candidates, key=len, reverse=True)


def redact_text(text: str, repo_root: Path | None = None) -> str:
    """Strip all real secrets, server keys, org tokens, and auth headers from text."""
    redacted = text
    for secret in collect_known_secrets(repo_root):
        if secret in redacted:
            redacted = redacted.replace(secret, "<REDACTED>")
    for pattern, replacement in REDACT_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def write_redacted(path: Path, content: str, repo_root: Path | None = None) -> Path:
    """Write text to disk only after passing through the secret redactor."""
    path.parent.mkdir(parents=True, exist_ok=True)
    sanitized = redact_text(content, repo_root=repo_root)
    path.write_text(sanitized, encoding="utf-8")
    return path


def scan_text_for_secrets(
    text: str,
    location: str,
    repo_root: Path | None = None,
    *,
    strict_proof_mode: bool = False,
) -> list[SecretFinding]:
    """Scan text for leaked secrets, returning redacted finding summaries (never raw secrets)."""
    findings: list[SecretFinding] = []
    known_secrets = collect_known_secrets(repo_root)

    effective_location = location
    for idx, line in enumerate(text.splitlines(), start=1):
        if location == "git-log" and line.startswith("diff --git "):
            parts = line.split(" ")
            if len(parts) >= 4 and parts[3].startswith("b/"):
                effective_location = parts[3][2:]
        loc = f"{location}:{idx}"
        for secret in known_secrets:
            if secret in line:
                findings.append(
                    SecretFinding(
                        location=loc,
                        rule="known_env_secret",
                        preview=f"matched secret len={len(secret)}",
                    )
                )
        for rule, pattern in AUDIT_PATTERNS:
            for match in pattern.finditer(line):
                token = match.group(0)
                if any(allowed in token for allowed in ALLOWED_CONTRACT_LITERALS):
                    if not strict_proof_mode or "fs_sandbox_client_key" in token:
                        continue
                if not strict_proof_mode and (
                    "/tests/" in effective_location or effective_location.startswith("tests/")
                ):
                    if any(mock in token for mock in ALLOWED_TEST_MOCK_LITERALS):
                        continue
                findings.append(
                    SecretFinding(
                        location=loc,
                        rule=rule,
                        preview=f"{token[:4]}...({len(token)} chars)",
                    )
                )
        if strict_proof_mode:
            # In proof/**, no raw Authorization/xi-api-key token or ser.*/sk_* token (even sandbox) may appear unredacted
            if re.search(
                r"(?:Authorization\s*:\s*(?:Api-Key|Bearer|Token)\s+|xi-api-key\s*:\s*)(?!<REDACTED>)\S+",
                line,
                re.I,
            ):
                findings.append(
                    SecretFinding(location=loc, rule="proof_unredacted_auth", preview="Authorization/xi-api-key header")
                )
            if re.search(r"\bser\.(?!<REDACTED>)[A-Za-z0-9._-]+", line):
                findings.append(
                    SecretFinding(location=loc, rule="proof_unredacted_ser_key", preview="ser.* token")
                )
            if re.search(r"\bsk_(?!<REDACTED>)[a-f0-9]{20,}", line):
                findings.append(
                    SecretFinding(location=loc, rule="proof_unredacted_elevenlabs_key", preview="sk_* token")
                )

    return findings
