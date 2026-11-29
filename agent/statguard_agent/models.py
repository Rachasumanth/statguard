"""Typed data models and exit-code constants for StatGuard (`CONTRACTS.md` Section 5.4).

Exit codes: `0` SHIP_READY/ok, `1` API/config/security error, `2` statistical gate blocked,
`3` human operator declined/aborted approval.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BLOCKED = 2
EXIT_ABORTED = 3


class Verdict(str, Enum):
    """Release gate verdicts produced by the Bayesian Gatekeeper."""

    SHIP_READY = "SHIP_READY"
    BLOCKED_COLLECTING_DATA = "BLOCKED_COLLECTING_DATA"
    BLOCKED_INCONCLUSIVE = "BLOCKED_INCONCLUSIVE"
    BLOCKED_GUARDRAIL = "BLOCKED_GUARDRAIL"
    BLOCKED_SRM = "BLOCKED_SRM"


@dataclass
class MetricEvaluation:
    """Evaluated statistical summary for one goal or guardrail metric."""

    metric_id: int
    name: str
    control_n: int
    control_rate: float
    variant_n: int
    variant_rate: float
    lift: float | None
    ci_low: float | None
    ci_high: float | None
    chance_to_win: float | None
    additional_sessions_needed_per_arm: int | None = None
    inference_source: str = "flagsmith_warehouse"
    expected_direction: str = field(default="increase", repr=False)
    control_sum: float = field(default=0.0, repr=False)
    variant_sum: float = field(default=0.0, repr=False)

    @property
    def crosses_zero(self) -> bool | None:
        if (
            self.ci_low is None
            or self.ci_high is None
            or not math.isfinite(self.ci_low)
            or not math.isfinite(self.ci_high)
        ):
            return None
        return self.ci_low <= 0.0 <= self.ci_high

    def to_dict(self) -> dict[str, Any]:
        """Serialize metric evaluation to canonical StatGuard JSON schema."""
        return {
            "metric_id": self.metric_id,
            "name": self.name,
            "control_n": self.control_n,
            "control_rate": round(self.control_rate, 6),
            "variant_n": self.variant_n,
            "variant_rate": round(self.variant_rate, 6),
            "lift": round(self.lift, 6) if self.lift is not None else None,
            "ci_low": round(self.ci_low, 6) if self.ci_low is not None else None,
            "ci_high": round(self.ci_high, 6) if self.ci_high is not None else None,
            "crosses_zero": self.crosses_zero,
            "chance_to_win": round(self.chance_to_win, 6) if self.chance_to_win is not None else None,
            "additional_sessions_needed_per_arm": self.additional_sessions_needed_per_arm,
            "inference_source": self.inference_source,
        }


@dataclass
class EvaluationReport:
    """Full Gatekeeper evaluation verdict matching CONTRACTS.md Section 5.4."""

    experiment_id: int
    feature_name: str
    verdict: Verdict
    srm_p_value: float | None
    winning_variant: str | None
    winning_variant_id: int | None
    goal_metrics: list[MetricEvaluation]
    guardrail_metrics: list[MetricEvaluation]
    reasons: list[str]
    warnings: list[str] = field(default_factory=list)
    inference_source: str = "flagsmith_warehouse"
    project_id: int | None = field(default=None, repr=False)
    feature_id: int | None = field(default=None, repr=False)
    control_value: str | None = field(default=None, repr=False)
    variant_keys: list[str] = field(default_factory=list, repr=False)
    experiment_status: str | None = field(default=None, repr=False)
    rate_limited_refresh: bool = field(default=False, repr=False)
    environment_id: int | None = field(default=None, repr=False)
    environment_name: str | None = field(default=None, repr=False)
    experiment_name: str | None = field(default=None, repr=False)
    experiment_hypothesis: str | None = field(default=None, repr=False)
    fenced_metadata: dict[str, Any] = field(default_factory=dict, repr=False)
    feature_archived: bool = field(default=False, repr=False)
    rollout_decision: str | None = field(default=None, repr=False)
    rollout_variant_id: int | None = field(default=None, repr=False)
    env_raw: dict[str, Any] | None = field(default=None, repr=False)
    experiment_raw: dict[str, Any] | None = field(default=None, repr=False)
    feature_raw: dict[str, Any] | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON matching CONTRACTS.md Section 5.4."""
        payload: dict[str, Any] = {
            "experiment_id": self.experiment_id,
            "feature_name": self.feature_name,
            "verdict": self.verdict.value,
            "srm_p_value": round(self.srm_p_value, 6) if self.srm_p_value is not None else None,
            "winning_variant": self.winning_variant,
            "winning_variant_id": self.winning_variant_id,
            "inference_source": self.inference_source,
            "goal_metrics": [m.to_dict() for m in self.goal_metrics],
            "guardrail_metrics": [m.to_dict() for m in self.guardrail_metrics],
            "reasons": list(self.reasons),
        }
        if self.warnings:
            payload["warnings"] = list(self.warnings)
        return payload


@dataclass
class DoctorCheck:
    """Single diagnostic check produced by the Preflight Experiment Doctor."""

    name: str
    status: str  # "pass" | "warn" | "fail"
    message: str
    fix: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "message": self.message,
        }
        if self.fix:
            payload["fix"] = self.fix
        if self.details:
            payload["details"] = self.details
        return payload


@dataclass
class DoctorReport:
    """Structured diagnostic report produced by `run_doctor` / `statguard doctor`."""

    status: str  # "PASS" | "WARN" | "FAIL"
    healthy: bool
    mode: str
    admin_api_url: str
    environment_name: str | None
    experiment_id: int | None
    feature_name: str | None
    warehouse_mode: str
    checks: list[DoctorCheck] = field(default_factory=list)
    fixes: list[str] = field(default_factory=list)
    fenced_metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "healthy": self.healthy,
            "mode": self.mode,
            "admin_api_url": self.admin_api_url,
            "environment_name": self.environment_name,
            "experiment_id": self.experiment_id,
            "feature_name": self.feature_name,
            "warehouse_mode": self.warehouse_mode,
            "checks": [c.to_dict() for c in self.checks],
            "fixes": list(self.fixes),
            "fenced_metadata": dict(self.fenced_metadata),
        }


@dataclass
class DeadCodeScanReport:
    """Structured inventory of flag references and StatGuard markers in a directory."""

    flag_name: str
    search_path: str
    total_hits: int
    marker_blocks: int
    only_for_files: list[dict[str, Any]] = field(default_factory=list)
    experiment_test_files: list[dict[str, Any]] = field(default_factory=list)
    generic_references: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "flag_name": self.flag_name,
            "search_path": self.search_path,
            "total_hits": self.total_hits,
            "marker_blocks": self.marker_blocks,
            "only_for_files": list(self.only_for_files),
            "experiment_test_files": list(self.experiment_test_files),
            "generic_references": list(self.generic_references),
        }


@dataclass
class JanitorPlan:
    """In-memory planned dead-code removal diff and affected file lists."""

    flag_name: str
    winning_variant: str
    app_dir: str
    modified_files: dict[str, str] = field(default_factory=dict)
    deleted_files: list[str] = field(default_factory=list)
    diff_preview: str = ""
    repo_rel_app: str | None = None

    def summary_lines(self) -> list[str]:
        lines = [
            f"Retiring flag '{self.flag_name}' -> shipping variant '{self.winning_variant}'",
            f"Files to modify ({len(self.modified_files)}): {', '.join(sorted(self.modified_files)) or 'none'}",
            f"Files to delete ({len(self.deleted_files)}): {', '.join(sorted(self.deleted_files)) or 'none'}",
        ]
        return lines


@dataclass
class ShipReport:
    """Final result emitted by `statguard ship`."""

    experiment_id: int
    feature_name: str
    verdict: str
    approved: bool
    dry_run: bool
    skip_pr: bool
    winning_variant: str | None
    winning_variant_id: int | None
    completed_experiment: bool = False
    archived_feature: bool = False
    archive_method: str | None = None
    modified_files: list[str] = field(default_factory=list)
    deleted_files: list[str] = field(default_factory=list)
    remaining_references: int = 0
    build_passed: bool | None = None
    tests_passed: bool | None = None
    branch_name: str | None = None
    commit_sha: str | None = None
    pr_url: str | None = None
    pr_payload: dict[str, Any] | None = None
    diff_preview: str = ""
    snapshot_path: str | None = None
    rollback_command: str | None = None
    environment_name: str | None = None
    allow_prod: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "experiment_id": self.experiment_id,
            "feature_name": self.feature_name,
            "verdict": self.verdict,
            "approved": self.approved,
            "dry_run": self.dry_run,
            "skip_pr": self.skip_pr,
            "winning_variant": self.winning_variant,
            "winning_variant_id": self.winning_variant_id,
            "completed_experiment": self.completed_experiment,
            "archived_feature": self.archived_feature,
            "archive_method": self.archive_method,
            "modified_files": list(self.modified_files),
            "deleted_files": list(self.deleted_files),
            "remaining_references": self.remaining_references,
            "build_passed": self.build_passed,
            "tests_passed": self.tests_passed,
            "branch_name": self.branch_name,
            "commit_sha": self.commit_sha,
            "pr_url": self.pr_url,
            "pr_payload": self.pr_payload,
        }
        if self.snapshot_path is not None:
            payload["snapshot_path"] = self.snapshot_path
        if self.rollback_command is not None:
            payload["rollback_command"] = self.rollback_command
        if self.environment_name is not None:
            payload["environment_name"] = self.environment_name
        if self.allow_prod:
            payload["allow_prod"] = self.allow_prod
        return payload
