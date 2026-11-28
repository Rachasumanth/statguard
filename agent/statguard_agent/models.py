"""Typed data models and constants for StatGuard."""

from __future__ import annotations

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
    expected_direction: str = field(default="increase", repr=False)
    control_sum: float = field(default=0.0, repr=False)
    variant_sum: float = field(default=0.0, repr=False)

    def to_dict(self) -> dict[str, Any]:
        """Serialize strictly to the CONTRACTS.md Section 5.4 metric JSON schema."""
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
            "chance_to_win": round(self.chance_to_win, 6) if self.chance_to_win is not None else None,
            "additional_sessions_needed_per_arm": self.additional_sessions_needed_per_arm,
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
    project_id: int | None = field(default=None, repr=False)
    feature_id: int | None = field(default=None, repr=False)
    control_value: str | None = field(default=None, repr=False)
    variant_keys: list[str] = field(default_factory=list, repr=False)
    experiment_status: str | None = field(default=None, repr=False)
    rate_limited_refresh: bool = field(default=False, repr=False)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON matching CONTRACTS.md Section 5.4."""
        payload: dict[str, Any] = {
            "experiment_id": self.experiment_id,
            "feature_name": self.feature_name,
            "verdict": self.verdict.value,
            "srm_p_value": round(self.srm_p_value, 6) if self.srm_p_value is not None else None,
            "winning_variant": self.winning_variant,
            "winning_variant_id": self.winning_variant_id,
            "goal_metrics": [m.to_dict() for m in self.goal_metrics],
            "guardrail_metrics": [m.to_dict() for m in self.guardrail_metrics],
            "reasons": list(self.reasons),
        }
        if self.warnings:
            payload["warnings"] = list(self.warnings)
        return payload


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

    def to_dict(self) -> dict[str, Any]:
        return {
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
