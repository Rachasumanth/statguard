"""Security hardening for StatGuard: untrusted text fencing, HMAC challenge-response,
pre-write snapshots, 1-line rollback commands, and production environment guardrails.

WHY these guards exist for Flagsmith + AI Agents (Track 02):
- Untrusted Flagsmith fields (feature names, hypotheses, metric names) can contain
  ANSI escapes, Unicode BiDi overrides (`U+202E`), or prompt-injection tag spoofing;
  `sanitize_untrusted_text` + `fence_untrusted_text` neutralize them before LLM/CLI display.
- A static literal `"APPROVE"` in MCP schemas lets an LLM forge approval; StatGuard issues
  a short-lived, single-use, HMAC-SHA256-signed `challenge_id` that can ONLY be confirmed
  in an interactive human TTY (`statguard confirm <id>`).
- `.statguard/` state writes use exclusive `fcntl.flock` + `RLock` + `fsync` atomic temp
  renames so concurrent MCP/CLI calls cannot double-consume challenges or corrupt JSON.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import sys
import threading
import time
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

PROD_PATTERN = re.compile(
    r"(^|[-_.\s/])(prod|production|live)($|[-_.\s/])",
    re.IGNORECASE,
)

_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_WHITESPACE_RUN_RE = re.compile(r"[ \t\r\n\f\v]+")
_SAFE_FIELD_RE = re.compile(r"[^A-Za-z0-9_.-]+")

DEFAULT_CHALLENGE_TTL_SECONDS = 900
_STALE_CONSUMED_PRUNE_SECONDS = 86400

# Process-local RLock + depth map prevents intra-process flock deadlocks when helpers nest,
# while fcntl.flock serializes read-modify-write cycles across separate CLI/MCP processes.
_PROCESS_STATE_LOCK = threading.RLock()
_LOCK_DEPTH: dict[Path, int] = {}


@contextmanager
def _state_lock(resolved_state_dir: Path) -> Iterator[None]:
    """Acquire an exclusive thread- and process-safe lock on `resolved_state_dir`."""
    resolved_state_dir.mkdir(parents=True, exist_ok=True)
    key = resolved_state_dir.resolve()
    with _PROCESS_STATE_LOCK:
        depth = _LOCK_DEPTH.get(key, 0)
        if depth > 0 or fcntl is None:
            _LOCK_DEPTH[key] = depth + 1
            try:
                yield
            finally:
                if _LOCK_DEPTH[key] <= 1:
                    _LOCK_DEPTH.pop(key, None)
                else:
                    _LOCK_DEPTH[key] -= 1
            return

        lock_path = key / ".state.lock"
        with lock_path.open("a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            _LOCK_DEPTH[key] = 1
            try:
                yield
            finally:
                _LOCK_DEPTH.pop(key, None)
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


class SecurityError(Exception):
    """Raised on approval challenge failures, HMAC tampering, TTY blocks, or prod guards."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


def sanitize_untrusted_text(text: Any) -> str:
    """Strip ANSI escapes, Unicode format/BiDi/tag chars (`Cf`), and control characters."""
    if text is None:
        return ""
    raw = str(text)
    # Strip ANSI terminal escapes before removing control chars so CSI tails aren't left behind.
    raw = _ANSI_ESCAPE_RE.sub(" ", raw)

    cleaned_chars: list[str] = []
    for ch in raw:
        cat = unicodedata.category(ch)
        codepoint = ord(ch)
        if cat in ("Cf", "Cs", "Co"):
            continue
        if 0xE0000 <= codepoint <= 0xE007F:
            continue
        if cat == "Cc":
            if ch in ("\n", "\r", "\t"):
                cleaned_chars.append(" ")
            continue
        cleaned_chars.append(ch)

    collapsed = _WHITESPACE_RUN_RE.sub(" ", "".join(cleaned_chars)).strip()
    return collapsed


def fence_untrusted_text(text: Any, *, field: str = "metadata") -> str:
    """Sanitize untrusted Flagsmith metadata and wrap it in non-escapable boundary fences."""
    cleaned = sanitize_untrusted_text(text)
    escaped = cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    safe_field = _SAFE_FIELD_RE.sub("_", field).strip("_") or "metadata"
    return f'<untrusted_flagsmith_data field="{safe_field}">{escaped}</untrusted_flagsmith_data>'


def is_prod_environment(env_name: str | None) -> bool:
    """Return True if an environment name matches production keywords (`prod|production|live`)."""
    cleaned = sanitize_untrusted_text(env_name)
    if not cleaned:
        return False
    return bool(PROD_PATTERN.search(cleaned))


def require_prod_opt_in(env_name: str | None, *, allow_prod: bool = False) -> None:
    """Block mutations in production-named environments unless explicit opt-in is provided."""
    if not is_prod_environment(env_name):
        return
    if allow_prod:
        return
    safe_name = sanitize_untrusted_text(env_name)
    raise SecurityError(
        "PROD_GUARD_REQUIRED",
        (
            f"Refused mutation on production environment '{safe_name}' without explicit "
            "opt-in (--allow-prod / allow_prod=True)."
        ),
        details={"environment_name": safe_name, "allow_prod": False, "mutations_performed": []},
    )


def resolve_state_dir(
    *,
    repo_root: Path | None = None,
    state_dir: Path | None = None,
) -> Path:
    """Resolve `.statguard` state directory without writing outside the target root."""
    if state_dir is not None:
        return state_dir.resolve()
    env_override = os.environ.get("STATGUARD_STATE_DIR", "").strip()
    if env_override:
        return Path(env_override).resolve()
    base = repo_root.resolve() if repo_root is not None else Path.cwd().resolve()
    return base / ".statguard"


def _atomic_write_text(path: Path, content: str, *, mode: int = 0o600) -> None:
    """Atomically write `content` with restrictive `0o600` perms, fsync, and temp cleanup."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _get_hmac_secret(resolved_state_dir: Path) -> bytes:
    env_secret = os.environ.get("STATGUARD_APPROVAL_HMAC_SECRET", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")
    with _state_lock(resolved_state_dir):
        key_file = resolved_state_dir / ".hmac_secret"
        if key_file.is_file():
            raw = key_file.read_text(encoding="utf-8").strip()
            if raw:
                return raw.encode("utf-8")
        generated = secrets.token_hex(32)
        _atomic_write_text(key_file, generated + "\n", mode=0o600)
        return generated.encode("utf-8")


@dataclass
class ApprovalChallenge:
    """HMAC-signed single-use human approval challenge for mutating MCP/CLI actions."""

    challenge_id: str
    nonce: str
    action: str
    experiment_id: int
    feature_name: str
    winning_variant: str
    winning_variant_id: int | None
    env_key: str
    env_name: str | None
    created_at: float
    expires_at: float
    status: str = "pending"
    confirmed_at: float | None = None
    consumed_at: float | None = None
    hmac_signature: str = ""

    def canonical_payload(self) -> bytes:
        data = {
            "challenge_id": self.challenge_id,
            "nonce": self.nonce,
            "action": self.action,
            "experiment_id": self.experiment_id,
            "feature_name": self.feature_name,
            "winning_variant": self.winning_variant,
            "winning_variant_id": self.winning_variant_id,
            "env_key": self.env_key,
            "env_name": self.env_name,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "status": self.status,
            "confirmed_at": self.confirmed_at,
            "consumed_at": self.consumed_at,
        }
        return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def sign(self, secret: bytes) -> None:
        self.hmac_signature = hmac.new(secret, self.canonical_payload(), hashlib.sha256).hexdigest()

    def verify_hmac(self, secret: bytes) -> bool:
        expected = hmac.new(secret, self.canonical_payload(), hashlib.sha256).hexdigest()
        return bool(self.hmac_signature) and hmac.compare_digest(self.hmac_signature, expected)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _approvals_file(resolved_state_dir: Path) -> Path:
    return resolved_state_dir / "pending_approvals.json"


def _load_challenges(resolved_state_dir: Path) -> dict[str, dict[str, Any]]:
    path = _approvals_file(resolved_state_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SecurityError("CORRUPT_APPROVAL_STORE", f"Could not parse {path}: {exc}") from exc
    if not isinstance(raw, dict):
        return {}
    challenges = raw.get("challenges")
    return dict(challenges) if isinstance(challenges, dict) else {}


def _save_challenges(resolved_state_dir: Path, challenges: dict[str, dict[str, Any]]) -> None:
    now = time.time()
    pruned: dict[str, dict[str, Any]] = {}
    for cid, entry in challenges.items():
        if not isinstance(entry, dict):
            continue
        try:
            exp = float(entry.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            exp = 0.0
        status = entry.get("status")
        if status in ("consumed", "pending", "confirmed") and (now - exp) > _STALE_CONSUMED_PRUNE_SECONDS:
            continue
        pruned[cid] = entry
    payload = {"version": 1, "challenges": pruned}
    _atomic_write_text(_approvals_file(resolved_state_dir), json.dumps(payload, indent=2) + "\n", mode=0o600)


def create_challenge(
    *,
    experiment_id: int,
    feature_name: str,
    winning_variant: str,
    winning_variant_id: int | None = None,
    action: str = "promote_winner",
    env_key: str = "",
    env_name: str | None = None,
    state_dir: Path | None = None,
    repo_root: Path | None = None,
    ttl_seconds: int = DEFAULT_CHALLENGE_TTL_SECONDS,
) -> ApprovalChallenge:
    """Create and persist a short-lived HMAC-signed human approval challenge."""
    resolved = resolve_state_dir(repo_root=repo_root, state_dir=state_dir)
    with _state_lock(resolved):
        secret = _get_hmac_secret(resolved)
        now = time.time()
        challenge = ApprovalChallenge(
            challenge_id=f"chg_{secrets.token_hex(8)}",
            nonce=secrets.token_hex(16),
            action=action,
            experiment_id=int(experiment_id),
            feature_name=sanitize_untrusted_text(feature_name),
            winning_variant=sanitize_untrusted_text(winning_variant),
            winning_variant_id=winning_variant_id,
            env_key=env_key,
            env_name=sanitize_untrusted_text(env_name) if env_name else None,
            created_at=now,
            expires_at=now + max(1, int(ttl_seconds)),
            status="pending",
        )
        challenge.sign(secret)
        challenges = _load_challenges(resolved)
        challenges[challenge.challenge_id] = challenge.to_dict()
        _save_challenges(resolved, challenges)
        return challenge


def get_challenge(
    challenge_id: str,
    *,
    state_dir: Path | None = None,
    repo_root: Path | None = None,
) -> ApprovalChallenge | None:
    """Return an existing HMAC-verified challenge by ID, or None if absent."""
    resolved = resolve_state_dir(repo_root=repo_root, state_dir=state_dir)
    if not _approvals_file(resolved).is_file():
        return None
    with _state_lock(resolved):
        challenges = _load_challenges(resolved)
        raw = challenges.get(challenge_id)
        if not isinstance(raw, dict):
            return None
        try:
            challenge = ApprovalChallenge(**raw)
        except TypeError as exc:
            raise SecurityError(
                "INVALID_APPROVAL_RECORD",
                f"Malformed challenge record '{challenge_id}': {exc}",
                details={"challenge_id": challenge_id, "mutations_performed": []},
            ) from exc
        secret = _get_hmac_secret(resolved)
        if not challenge.verify_hmac(secret):
            raise SecurityError("INVALID_APPROVAL_SIGNATURE", f"HMAC verification failed for '{challenge_id}'.")
        return challenge


def _load_and_verify_challenge(
    challenge_id: str,
    resolved_state_dir: Path,
) -> tuple[ApprovalChallenge, dict[str, dict[str, Any]], bytes]:
    if not challenge_id or not isinstance(challenge_id, str):
        raise SecurityError("HUMAN_APPROVAL_REQUIRED", "Missing challenge_id.")
    challenges = _load_challenges(resolved_state_dir)
    raw = challenges.get(challenge_id)
    if not isinstance(raw, dict):
        raise SecurityError(
            "CHALLENGE_NOT_FOUND",
            f"Approval challenge '{challenge_id}' does not exist or was purged.",
            details={"challenge_id": challenge_id, "mutations_performed": []},
        )
    try:
        challenge = ApprovalChallenge(**raw)
    except TypeError as exc:
        raise SecurityError(
            "INVALID_APPROVAL_RECORD",
            f"Malformed challenge record '{challenge_id}': {exc}",
            details={"challenge_id": challenge_id, "mutations_performed": []},
        ) from exc

    secret = _get_hmac_secret(resolved_state_dir)
    if not challenge.verify_hmac(secret):
        raise SecurityError(
            "INVALID_APPROVAL_SIGNATURE",
            f"HMAC signature verification failed for challenge '{challenge_id}'.",
            details={"challenge_id": challenge_id, "mutations_performed": []},
        )
    return challenge, challenges, secret


def confirm_challenge_cli(
    challenge_id: str,
    *,
    state_dir: Path | None = None,
    repo_root: Path | None = None,
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
    require_tty: bool = True,
) -> ApprovalChallenge:
    """Confirm a pending challenge from an interactive human TTY (`statguard confirm <id>`)."""
    resolved = resolve_state_dir(repo_root=repo_root, state_dir=state_dir)
    with _state_lock(resolved):
        challenge, _challenges, _secret = _load_and_verify_challenge(challenge_id, resolved)

        now = time.time()
        if challenge.status == "consumed":
            raise SecurityError(
                "CHALLENGE_ALREADY_CONSUMED",
                f"Challenge '{challenge_id}' has already been consumed.",
            )
        if challenge.status == "confirmed":
            if now > challenge.expires_at:
                raise SecurityError("CHALLENGE_EXPIRED", f"Challenge '{challenge_id}' has expired.")
            return challenge
        if challenge.status != "pending":
            raise SecurityError("INVALID_CHALLENGE_STATE", f"Unexpected challenge state: {challenge.status}")
        if now > challenge.expires_at:
            raise SecurityError("CHALLENGE_EXPIRED", f"Challenge '{challenge_id}' has expired.")

    stream = input_stream if input_stream is not None else sys.stdin
    is_tty = bool(getattr(stream, "isatty", lambda: False)())
    if require_tty and not is_tty:
        raise SecurityError(
            "NON_TTY_REFUSED",
            (
                "Refused confirmation: `statguard confirm` requires an interactive human TTY "
                "(piped/non-TTY stdin is blocked so agents cannot self-approve)."
            ),
            details={"challenge_id": challenge_id},
        )

    out = output_stream or sys.stdout
    exp_iso = datetime.fromtimestamp(challenge.expires_at, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    out.write(
        "\n".join(
            [
                f"=== StatGuard Human Approval Challenge: {challenge.challenge_id} ===",
                f"Action:          {challenge.action}",
                f"Experiment ID:   {challenge.experiment_id}",
                f"Feature Flag:    {fence_untrusted_text(challenge.feature_name, field='feature_name')}",
                f"Winning Variant: {challenge.winning_variant} (option_id={challenge.winning_variant_id})",
                f"Environment:     {challenge.env_name or 'unknown'}",
                f"Expires At:      {exp_iso}",
                "",
            ]
        )
    )
    prompt = f"Type APPROVE to confirm challenge {challenge.challenge_id}: "
    try:
        if input_stream is None and out is sys.stdout:
            response = input(prompt)
        else:
            out.write(prompt)
            out.flush()
            raw = stream.readline()
            if raw == "":
                raise SecurityError("APPROVAL_DECLINED", "Aborted on EOF.")
            response = raw
    except (EOFError, KeyboardInterrupt) as exc:
        raise SecurityError("APPROVAL_DECLINED", "Aborted by operator.") from exc

    if response.rstrip("\r\n") != "APPROVE":
        raise SecurityError(
            "APPROVAL_DECLINED",
            "Confirmation declined (expected exact 'APPROVE'). Challenge remains unconfirmed.",
        )

    # Re-acquire lock and re-verify state after blocking on TTY input so concurrent
    # expiration/consumption cannot be overwritten (TOCTOU protection).
    with _state_lock(resolved):
        challenge, challenges, secret = _load_and_verify_challenge(challenge_id, resolved)
        now = time.time()
        if challenge.status == "consumed":
            raise SecurityError(
                "CHALLENGE_ALREADY_CONSUMED",
                f"Challenge '{challenge_id}' was already consumed.",
            )
        if now > challenge.expires_at:
            raise SecurityError("CHALLENGE_EXPIRED", f"Challenge '{challenge_id}' has expired.")
        if challenge.status == "confirmed":
            return challenge
        if challenge.status != "pending":
            raise SecurityError("INVALID_CHALLENGE_STATE", f"Unexpected challenge state: {challenge.status}")

        challenge.status = "confirmed"
        challenge.confirmed_at = now
        challenge.sign(secret)
        challenges[challenge.challenge_id] = challenge.to_dict()
        _save_challenges(resolved, challenges)
        return challenge


def verify_and_consume_approval(
    challenge_id: str,
    experiment_id: int,
    winning_variant: str,
    *,
    action: str = "promote_winner",
    feature_name: str | None = None,
    state_dir: Path | None = None,
    repo_root: Path | None = None,
) -> ApprovalChallenge:
    """Verify an HMAC-signed challenge was confirmed by a human and consume it once."""
    resolved = resolve_state_dir(repo_root=repo_root, state_dir=state_dir)
    with _state_lock(resolved):
        challenge, challenges, secret = _load_and_verify_challenge(challenge_id, resolved)

        now = time.time()
        if now > challenge.expires_at:
            raise SecurityError(
                "CHALLENGE_EXPIRED",
                f"Approval challenge '{challenge_id}' expired; re-run evaluation to issue a fresh challenge.",
                details={"challenge_id": challenge_id, "mutations_performed": []},
            )
        if challenge.status == "pending":
            raise SecurityError(
                "HUMAN_APPROVAL_REQUIRED",
                (
                    f"Challenge '{challenge_id}' is still pending human confirmation. "
                    f"Human must confirm via: statguard confirm {challenge_id}"
                ),
                details={"challenge_id": challenge_id, "status": "pending", "mutations_performed": []},
            )
        if challenge.status == "consumed":
            raise SecurityError(
                "CHALLENGE_ALREADY_CONSUMED",
                f"Challenge '{challenge_id}' was already used (single-use replay rejected).",
                details={"challenge_id": challenge_id, "status": "consumed", "mutations_performed": []},
            )
        if challenge.status != "confirmed":
            raise SecurityError(
                "INVALID_CHALLENGE_STATE",
                f"Challenge '{challenge_id}' has invalid state '{challenge.status}'.",
                details={"challenge_id": challenge_id, "mutations_performed": []},
            )

        clean_variant = sanitize_untrusted_text(winning_variant)
        clean_feature = sanitize_untrusted_text(feature_name) if feature_name is not None else None
        if (
            challenge.experiment_id != int(experiment_id)
            or challenge.winning_variant != clean_variant
            or challenge.action != action
            or (clean_feature is not None and challenge.feature_name != clean_feature)
        ):
            raise SecurityError(
                "CHALLENGE_BINDING_MISMATCH",
                (
                    f"Challenge '{challenge_id}' is bound to action={challenge.action}, "
                    f"experiment={challenge.experiment_id}, variant={challenge.winning_variant!r}, "
                    f"feature={challenge.feature_name!r}; cannot reuse for "
                    f"action={action}, experiment={experiment_id}, variant={clean_variant!r}."
                ),
                details={"challenge_id": challenge_id, "mutations_performed": []},
            )

        challenge.status = "consumed"
        challenge.consumed_at = now
        challenge.sign(secret)
        challenges[challenge.challenge_id] = challenge.to_dict()
        _save_challenges(resolved, challenges)
        return challenge


@dataclass(frozen=True)
class SnapshotReceipt:
    """Metadata and executable rollback command for a pre-write Flagsmith snapshot."""

    snapshot_path: str
    rollback_command: str
    created_at: str


def build_rollback_command(
    *,
    feature_name: str,
    admin_api_url: str,
    env_key: str,
    project_id: int | None,
    feature_detail: dict[str, Any] | None = None,
    feature_states: list[dict[str, Any]] | None = None,
) -> str:
    """Generate a single-line executable `flagsmith` CLI rollback command from pre-write state."""
    safe_feature = sanitize_untrusted_text(feature_name) or "unknown_feature"
    parts: list[str] = []

    unarchive_cmd = [
        "flagsmith",
        "feature",
        "update",
        safe_feature,
        "--unarchive",
    ]
    if project_id is not None:
        unarchive_cmd.extend(["-p", str(int(project_id))])
    unarchive_cmd.extend(["--api-url", admin_api_url, "--no-input", "--yes"])
    parts.append(shlex.join(unarchive_cmd))

    # Restore flag enabled state, default value, and multivariate weights if known
    env_state = (feature_detail or {}).get("environment_feature_state") or {}
    fs = (feature_states or [None])[0] if feature_states else None
    if isinstance(fs, dict):
        enabled = fs.get("enabled")
        state_val_obj = fs.get("feature_state_value")
        if isinstance(state_val_obj, dict):
            raw_val = (
                state_val_obj.get("string_value")
                if state_val_obj.get("string_value") is not None
                else state_val_obj.get("integer_value")
                if state_val_obj.get("integer_value") is not None
                else state_val_obj.get("boolean_value")
            )
        else:
            raw_val = state_val_obj
        mv_allocs = fs.get("multivariate_feature_state_values") or []
    else:
        enabled = env_state.get("enabled", (feature_detail or {}).get("default_enabled", True))
        raw_val = env_state.get("feature_state_value", (feature_detail or {}).get("initial_value"))
        mv_allocs = []

    opt_lookup: dict[int, str] = {}
    weight_args: list[str] = []
    for opt in (feature_detail or {}).get("multivariate_options") or []:
        oid = opt.get("id")
        if not isinstance(oid, int):
            continue
        label = sanitize_untrusted_text(opt.get("key") or opt.get("string_value") or str(oid))
        opt_lookup[oid] = label
        if not mv_allocs and opt.get("default_percentage_allocation") is not None:
            pct = float(opt["default_percentage_allocation"])
            weight_args.append(f"{label}={pct:g}")

    for mv in mv_allocs:
        oid = mv.get("multivariate_feature_option")
        pct = mv.get("percentage_allocation")
        if isinstance(oid, int) and pct is not None:
            label = opt_lookup.get(oid, str(oid))
            weight_args.append(f"{label}={float(pct):g}")

    flag_cmd = [
        "flagsmith",
        "flag",
        "update",
        safe_feature,
        "--enable" if enabled is not False else "--disable",
    ]
    if raw_val is not None and str(raw_val) != "":
        flag_cmd.extend(["--value", sanitize_untrusted_text(raw_val)])
    for w in weight_args:
        flag_cmd.extend(["--weight", w])
    if env_key:
        flag_cmd.extend(["-e", env_key])
    if project_id is not None:
        flag_cmd.extend(["-p", str(int(project_id))])
    flag_cmd.extend(["--api-url", admin_api_url, "--no-input", "--yes"])
    parts.append(shlex.join(flag_cmd))

    return " && ".join(parts)


def save_prewrite_snapshot(
    *,
    experiment_id: int,
    feature_name: str,
    admin_api_url: str,
    env_key: str,
    project_id: int | None,
    feature_id: int | None,
    environment: dict[str, Any] | None = None,
    experiment: dict[str, Any] | None = None,
    feature_detail: dict[str, Any] | None = None,
    feature_states: list[dict[str, Any]] | None = None,
    state_dir: Path | None = None,
    repo_root: Path | None = None,
) -> SnapshotReceipt:
    """Persist exact Flagsmith pre-mutation state and generate a 1-line rollback command."""
    resolved = resolve_state_dir(repo_root=repo_root, state_dir=state_dir)
    snapshots_dir = resolved / "snapshots"
    now = datetime.now(timezone.utc)
    ts_slug = now.strftime("%Y%m%dT%H%M%SZ")
    created_iso = now.isoformat().replace("+00:00", "Z")

    rollback_cmd = build_rollback_command(
        feature_name=feature_name,
        admin_api_url=admin_api_url,
        env_key=env_key,
        project_id=project_id,
        feature_detail=feature_detail,
        feature_states=feature_states,
    )

    safe_env = {
        k: v
        for k, v in (environment or {}).items()
        if k in ("id", "name", "project", "use_v2_feature_versioning", "hide_disabled_flags")
    }
    payload = {
        "snapshot_version": 1,
        "created_at": created_iso,
        "experiment_id": int(experiment_id),
        "project_id": project_id,
        "feature_id": feature_id,
        "feature_name": sanitize_untrusted_text(feature_name),
        "admin_api_url": admin_api_url,
        "environment": safe_env,
        "experiment_before": experiment,
        "feature_before": feature_detail,
        "feature_states_before": feature_states or [],
        "rollback_command": rollback_cmd,
    }
    content = json.dumps(payload, indent=2) + "\n"
    # Lock snapshot path selection + atomic write so same-second calls never overwrite each other.
    with _state_lock(resolved):
        snapshot_path = snapshots_dir / f"{int(experiment_id)}-{ts_slug}.json"
        if snapshot_path.exists():
            snapshot_path = snapshots_dir / f"{int(experiment_id)}-{ts_slug}-{secrets.token_hex(3)}.json"
        _atomic_write_text(snapshot_path, content, mode=0o600)
    return SnapshotReceipt(
        snapshot_path=str(snapshot_path),
        rollback_command=rollback_cmd,
        created_at=created_iso,
    )
