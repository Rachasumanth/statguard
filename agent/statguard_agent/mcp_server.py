"""Spec-compliant JSON-RPC 2.0 MCP stdio server for StatGuard."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Sequence, TextIO

from .client import (
    FlagsmithClient,
    FlagsmithConfig,
    SecretRedactor,
    StatGuardError,
    load_config,
)
from .gatekeeper import evaluate_experiment
from .janitor import (
    JanitorError,
    apply_dead_code_cleanup,
    create_cleanup_branch_and_pr,
    plan_dead_code_cleanup,
    run_app_build_and_tests,
    verify_plan_clears_references,
)
from .models import EXIT_OK, EvaluationReport, MetricEvaluation, Verdict

MCP_SERVER_NAME = "statguard-mcp"
MCP_SERVER_VERSION = "0.1.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

VERDICT_TO_GATE_STATUS: dict[Verdict, str] = {
    Verdict.SHIP_READY: "READY_FOR_APPROVAL",
    Verdict.BLOCKED_INCONCLUSIVE: "BLOCK_MIRAGE",
    Verdict.BLOCKED_GUARDRAIL: "BLOCK_GUARDRAIL",
    Verdict.BLOCKED_COLLECTING_DATA: "COLLECTING",
    Verdict.BLOCKED_SRM: "BLOCK_SRM",
}


class RefusalError(StatGuardError):
    """Raised when a safety gate or human-approval requirement blocks an operation."""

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


def normalize_gate_status(verdict: Verdict) -> str:
    """Map internal StatGuard Verdict to normalized MCP gate_status."""
    return VERDICT_TO_GATE_STATUS[verdict]


def _metric_ci_summary(metric: MetricEvaluation, role: str) -> dict[str, Any]:
    crosses_zero: bool | None = None
    if metric.ci_low is not None and metric.ci_high is not None:
        crosses_zero = metric.ci_low <= 0.0 <= metric.ci_high
    return {
        "metric_id": metric.metric_id,
        "name": metric.name,
        "role": role,
        "lift": round(metric.lift, 6) if metric.lift is not None else None,
        "ci_low": round(metric.ci_low, 6) if metric.ci_low is not None else None,
        "ci_high": round(metric.ci_high, 6) if metric.ci_high is not None else None,
        "crosses_zero": crosses_zero,
        "chance_to_win": round(metric.chance_to_win, 6) if metric.chance_to_win is not None else None,
        "additional_sessions_needed_per_arm": metric.additional_sessions_needed_per_arm,
    }


def _build_redactor(
    config: FlagsmithConfig | None = None,
    extra_secrets: Sequence[str | None] = (),
) -> SecretRedactor:
    redactor = SecretRedactor()
    if config is not None:
        redactor.add(config.api_key)
        redactor.add(config.env_key)
    for key_name, key_val in os.environ.items():
        if any(
            tok in key_name
            for tok in ("API_KEY", "SERVER_KEY", "TOKEN", "SECRET", "ENVIRONMENT_KEY", "CLIENT_KEY", "ENV_KEY")
        ):
            redactor.add(key_val)
    for secret in extra_secrets:
        redactor.add(secret)
    return redactor


def _redact_obj(obj: Any, redactor: SecretRedactor) -> Any:
    if isinstance(obj, str):
        return redactor.redact(obj)
    if isinstance(obj, list):
        return [_redact_obj(item, redactor) for item in obj]
    if isinstance(obj, dict):
        return {str(k): _redact_obj(v, redactor) for k, v in obj.items()}
    return obj


def _parse_optional_bool(arguments: dict[str, Any], key: str, default: bool) -> bool:
    if key not in arguments or arguments[key] is None:
        return default
    val = arguments[key]
    if not isinstance(val, bool):
        raise RefusalError("INVALID_ARGUMENT", f"Argument '{key}' must be a boolean.")
    return val


def _parse_optional_str(arguments: dict[str, Any], key: str) -> str | None:
    if key not in arguments or arguments[key] is None:
        return None
    val = arguments[key]
    if not isinstance(val, str):
        raise RefusalError("INVALID_ARGUMENT", f"Argument '{key}' must be a string.")
    return val


def _parse_required_int(arguments: dict[str, Any], key: str) -> int:
    if key not in arguments or arguments[key] is None:
        raise RefusalError("INVALID_ARGUMENT", f"Missing required integer argument '{key}'.")
    val = arguments[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise RefusalError("INVALID_ARGUMENT", f"Argument '{key}' must be an integer.")
    return val


def _parse_required_str(arguments: dict[str, Any], key: str) -> str:
    val = _parse_optional_str(arguments, key)
    if not val or not val.strip():
        raise RefusalError("INVALID_ARGUMENT", f"Missing required non-empty string argument '{key}'.")
    return val.strip()


def _parse_optional_int(arguments: dict[str, Any], key: str) -> int | None:
    if key not in arguments or arguments[key] is None:
        return None
    val = arguments[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise RefusalError("INVALID_ARGUMENT", f"Argument '{key}' must be an integer.")
    return val


def _resolve_repo_root(arguments: dict[str, Any]) -> Path:
    raw = _parse_optional_str(arguments, "repo_root")
    return Path(raw).resolve() if raw else Path.cwd()


def _evaluation_to_gate_payload(report: EvaluationReport) -> dict[str, Any]:
    gate_status = normalize_gate_status(report.verdict)
    shippable = report.verdict == Verdict.SHIP_READY
    payload = report.to_dict()
    payload["gate_status"] = gate_status
    payload["shippable"] = shippable
    payload["block_reasons"] = [] if shippable else list(report.reasons)
    payload["credible_intervals"] = [
        *(_metric_ci_summary(m, "goal") for m in report.goal_metrics),
        *(_metric_ci_summary(m, "guardrail") for m in report.guardrail_metrics),
    ]
    payload["rate_limited_refresh"] = report.rate_limited_refresh
    return payload


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "statguard_inspect_experiment",
        "description": (
            "Read-only inspection of Flagsmith experiment state, variant allocations, "
            "and statistical health without mutating Flagsmith or leaking secrets."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["experiment_id"],
            "properties": {
                "experiment_id": {
                    "type": "integer",
                    "description": "Flagsmith experiment ID to inspect.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["sandbox", "cloud"],
                    "description": "Flagsmith target mode (defaults to STATGUARD_MODE or 'sandbox').",
                },
                "env_key": {
                    "type": "string",
                    "description": "Optional Flagsmith environment key override.",
                },
                "refresh": {
                    "type": "boolean",
                    "default": True,
                    "description": "Trigger Flagsmith results refresh before evaluating.",
                },
                "repo_root": {
                    "type": "string",
                    "description": "Optional repository root for .env / .env.sandbox lookup.",
                },
            },
        },
    },
    {
        "name": "statguard_evaluate_gate",
        "description": (
            "Evaluate StatGuard Bayesian release gates: Gate 1 SRM, Gate 2 minimum sample floor, "
            "Gate 3 95% credible interval (catches Bayesian Mirages), and Gate 4 guardrails."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["experiment_id"],
            "properties": {
                "experiment_id": {
                    "type": "integer",
                    "description": "Flagsmith experiment ID to evaluate.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["sandbox", "cloud"],
                    "description": "Flagsmith target mode (defaults to STATGUARD_MODE or 'sandbox').",
                },
                "env_key": {
                    "type": "string",
                    "description": "Optional Flagsmith environment key override.",
                },
                "refresh": {
                    "type": "boolean",
                    "default": True,
                    "description": "Trigger Flagsmith results refresh before evaluating.",
                },
                "repo_root": {
                    "type": "string",
                    "description": "Optional repository root for .env / .env.sandbox lookup.",
                },
            },
        },
    },
    {
        "name": "statguard_promote_winner",
        "description": (
            "Complete a Flagsmith experiment by rolling out the winning variant and archiving the flag. "
            "Strictly requires BOTH explicit human approval (human_approved=true and approval_token='APPROVE') "
            "AND a live READY_FOR_APPROVAL / SHIP_READY gate verdict. Refuses with zero mutations otherwise."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["experiment_id", "human_approved", "approval_token"],
            "properties": {
                "experiment_id": {
                    "type": "integer",
                    "description": "Flagsmith experiment ID to promote.",
                },
                "human_approved": {
                    "type": "boolean",
                    "description": "Must be explicitly true from a human operator.",
                },
                "approval_token": {
                    "type": "string",
                    "description": "Must equal exact 'APPROVE' from a human operator.",
                },
                "archive_flag": {
                    "type": "boolean",
                    "default": True,
                    "description": "Archive the retired feature flag after completing the experiment.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["sandbox", "cloud"],
                    "description": "Flagsmith target mode (defaults to STATGUARD_MODE or 'sandbox').",
                },
                "env_key": {
                    "type": "string",
                    "description": "Optional Flagsmith environment key override.",
                },
                "refresh": {
                    "type": "boolean",
                    "default": True,
                    "description": "Trigger Flagsmith results refresh during mandatory live gate check.",
                },
                "repo_root": {
                    "type": "string",
                    "description": "Optional repository root for .env / .env.sandbox lookup.",
                },
            },
        },
    },
    {
        "name": "statguard_cleanup_flag_debt",
        "description": (
            "Generate a deterministic dead-code removal unified diff and PR metadata payload for a retired "
            "Flagsmith flag (dry-run by default). Only writes files, runs build/tests, or creates a branch/PR "
            "when explicitly requested with apply=true and human approval."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["flag_name", "winning_variant"],
            "properties": {
                "flag_name": {
                    "type": "string",
                    "description": "Feature flag key to retire (e.g. workspace_onboarding_mode).",
                },
                "winning_variant": {
                    "type": "string",
                    "description": "Winning variant key to keep (e.g. preloaded_starter).",
                },
                "repo_root": {
                    "type": "string",
                    "default": ".",
                    "description": "Repository root containing app/ (default '.').",
                },
                "app_dir": {
                    "type": "string",
                    "description": "Optional explicit path to the application directory (defaults to <repo_root>/app).",
                },
                "experiment_id": {
                    "type": "integer",
                    "default": 1,
                    "description": "Flagsmith experiment ID for PR metadata.",
                },
                "winning_variant_id": {
                    "type": "integer",
                    "description": "Optional Flagsmith multivariate option ID for PR metadata.",
                },
                "known_variants": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional variant names for matching @statguard-flag-only-for files.",
                },
                "base_branch": {
                    "type": "string",
                    "default": "main",
                    "description": "Target base branch for PR metadata / gh pr create.",
                },
                "apply": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true (requires human_approved=true and approval_token='APPROVE'), apply cleanup and run build/tests.",
                },
                "commit_changes": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true (with apply=true), create cleanup git branch and commit changes.",
                },
                "create_pr": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true (with apply=true), push cleanup branch and open a GitHub PR.",
                },
                "human_approved": {
                    "type": "boolean",
                    "default": False,
                    "description": "Required true when apply=true.",
                },
                "approval_token": {
                    "type": "string",
                    "description": "Must equal 'APPROVE' when apply=true.",
                },
            },
        },
    },
]


class StatGuardMCPServer:
    """JSON-RPC 2.0 MCP stdio server wrapping StatGuard core modules."""

    def __init__(
        self,
        *,
        client_factory: Callable[[FlagsmithConfig], FlagsmithClient] | None = None,
    ) -> None:
        self._client_factory = client_factory or (lambda cfg: FlagsmithClient(cfg))
        self._tool_names = {tool["name"] for tool in TOOL_DEFINITIONS}

    @staticmethod
    def list_tools() -> list[dict[str, Any]]:
        return list(TOOL_DEFINITIONS)

    def _open_client(
        self,
        arguments: dict[str, Any],
    ) -> tuple[FlagsmithConfig, FlagsmithClient]:
        mode = _parse_optional_str(arguments, "mode")
        env_key = _parse_optional_str(arguments, "env_key")
        repo_root = _resolve_repo_root(arguments)
        config = load_config(mode=mode, env_key=env_key, repo_root=repo_root)
        return config, self._client_factory(config)

    def _tool_inspect_experiment(self, arguments: dict[str, Any]) -> dict[str, Any]:
        exp_id = _parse_required_int(arguments, "experiment_id")
        refresh = _parse_optional_bool(arguments, "refresh", True)

        config, client = self._open_client(arguments)
        with client:
            experiment = client.get_experiment(exp_id, config.env_key)
            report = evaluate_experiment(
                client,
                exp_id,
                env_key=config.env_key,
                refresh=refresh,
            )

        gate_status = normalize_gate_status(report.verdict)
        return {
            "mode": config.mode,
            "admin_api_url": config.admin_api_url,
            "project_id": report.project_id,
            "experiment_id": report.experiment_id,
            "experiment_name": experiment.get("name"),
            "experiment_status": report.experiment_status or experiment.get("status"),
            "feature_id": report.feature_id,
            "feature_name": report.feature_name,
            "control_value": report.control_value,
            "variant_keys": list(report.variant_keys),
            "winning_variant": report.winning_variant,
            "winning_variant_id": report.winning_variant_id,
            "verdict": report.verdict.value,
            "gate_status": gate_status,
            "srm_p_value": round(report.srm_p_value, 6) if report.srm_p_value is not None else None,
            "goal_metrics": [m.to_dict() for m in report.goal_metrics],
            "guardrail_metrics": [m.to_dict() for m in report.guardrail_metrics],
            "reasons": list(report.reasons),
            "warnings": list(report.warnings),
            "rate_limited_refresh": report.rate_limited_refresh,
        }

    def _tool_evaluate_gate(self, arguments: dict[str, Any]) -> dict[str, Any]:
        exp_id = _parse_required_int(arguments, "experiment_id")
        refresh = _parse_optional_bool(arguments, "refresh", True)

        config, client = self._open_client(arguments)
        with client:
            report = evaluate_experiment(
                client,
                exp_id,
                env_key=config.env_key,
                refresh=refresh,
            )
        return _evaluation_to_gate_payload(report)

    def _tool_promote_winner(self, arguments: dict[str, Any]) -> dict[str, Any]:
        exp_id = _parse_required_int(arguments, "experiment_id")
        human_approved = arguments.get("human_approved")
        approval_token = arguments.get("approval_token")
        archive_flag = _parse_optional_bool(arguments, "archive_flag", True)
        refresh = _parse_optional_bool(arguments, "refresh", True)

        # Strict check 1: explicit human approval required before any action
        if human_approved is not True or approval_token != "APPROVE":
            raise RefusalError(
                "HUMAN_APPROVAL_REQUIRED",
                (
                    "Refused promotion: explicit human approval is required "
                    "(human_approved=true AND approval_token='APPROVE'). Zero Flagsmith mutations performed."
                ),
                details={
                    "experiment_id": exp_id,
                    "human_approved": bool(human_approved is True),
                    "approval_token_valid": approval_token == "APPROVE",
                    "mutations_performed": [],
                },
            )

        # Strict check 2: ALWAYS re-run live gate evaluation from Flagsmith (non-bypassable)
        config, client = self._open_client(arguments)
        with client:
            report = evaluate_experiment(
                client,
                exp_id,
                env_key=config.env_key,
                refresh=refresh,
            )
            gate_status = normalize_gate_status(report.verdict)

            if report.verdict != Verdict.SHIP_READY:
                raise RefusalError(
                    "GATE_BLOCKED",
                    (
                        f"Refused promotion: experiment #{report.experiment_id} failed statistical gate "
                        f"(verdict={report.verdict.value}, gate_status={gate_status}). "
                        "Statistical blocks cannot be bypassed even with human approval. "
                        "Zero Flagsmith mutations performed."
                    ),
                    details={
                        "experiment_id": report.experiment_id,
                        "feature_name": report.feature_name,
                        "verdict": report.verdict.value,
                        "gate_status": gate_status,
                        "srm_p_value": round(report.srm_p_value, 6) if report.srm_p_value is not None else None,
                        "reasons": list(report.reasons),
                        "credible_intervals": [
                            *(_metric_ci_summary(m, "goal") for m in report.goal_metrics),
                            *(_metric_ci_summary(m, "guardrail") for m in report.guardrail_metrics),
                        ],
                        "mutations_performed": [],
                    },
                )

            if not report.winning_variant:
                raise RefusalError(
                    "NO_WINNING_VARIANT",
                    "Refused promotion: gate is SHIP_READY but no winning_variant could be resolved.",
                    details={
                        "experiment_id": report.experiment_id,
                        "verdict": report.verdict.value,
                        "gate_status": gate_status,
                        "mutations_performed": [],
                    },
                )

            rollout_decision = "variant" if report.winning_variant_id is not None else "control"
            completion_result = client.complete_experiment(
                report.experiment_id,
                rollout_decision=rollout_decision,
                rollout_variant=report.winning_variant_id,
                env_key=config.env_key,
            )

            archived_feature = False
            archive_method: str | None = None
            if archive_flag:
                archived_feature, archive_method = client.archive_feature(
                    project_id=report.project_id,
                    feature_id=report.feature_id,
                    feature_name=report.feature_name,
                )

        return {
            "promoted": True,
            "experiment_id": report.experiment_id,
            "feature_name": report.feature_name,
            "verdict": report.verdict.value,
            "gate_status": gate_status,
            "winning_variant": report.winning_variant,
            "winning_variant_id": report.winning_variant_id,
            "rollout_decision": rollout_decision,
            "completed_experiment": True,
            "completion_result": completion_result,
            "archived_feature": archived_feature,
            "archive_method": archive_method,
        }

    def _tool_cleanup_flag_debt(self, arguments: dict[str, Any]) -> dict[str, Any]:
        flag_name = _parse_required_str(arguments, "flag_name")
        winning_variant = _parse_required_str(arguments, "winning_variant")
        repo_root = _resolve_repo_root(arguments)
        raw_app_dir = _parse_optional_str(arguments, "app_dir")
        app_dir = Path(raw_app_dir).resolve() if raw_app_dir else (repo_root / "app")
        experiment_id = _parse_optional_int(arguments, "experiment_id") or 1
        winning_variant_id = _parse_optional_int(arguments, "winning_variant_id")
        base_branch = _parse_optional_str(arguments, "base_branch") or "main"

        apply_changes = _parse_optional_bool(arguments, "apply", False)
        commit_changes = _parse_optional_bool(arguments, "commit_changes", False)
        create_pr = _parse_optional_bool(arguments, "create_pr", False)
        human_approved = arguments.get("human_approved") is True
        approval_token = arguments.get("approval_token")

        raw_known = arguments.get("known_variants")
        known_variants: set[str] | None = None
        if raw_known is not None:
            if not isinstance(raw_known, list) or not all(isinstance(v, str) for v in raw_known):
                raise RefusalError("INVALID_ARGUMENT", "Argument 'known_variants' must be a list of strings.")
            known_variants = {v.strip() for v in raw_known if v.strip()}

        if (commit_changes or create_pr) and not apply_changes:
            raise RefusalError(
                "INVALID_ARGUMENT",
                "Arguments 'commit_changes' and 'create_pr' require 'apply=true'.",
            )

        if apply_changes and (not human_approved or approval_token != "APPROVE"):
            raise RefusalError(
                "HUMAN_APPROVAL_REQUIRED",
                (
                    "Refused applying dead-code cleanup to disk: apply=true requires "
                    "human_approved=true AND approval_token='APPROVE'. Use default apply=false for dry-run diff."
                ),
                details={
                    "flag_name": flag_name,
                    "winning_variant": winning_variant,
                    "applied": False,
                },
            )

        plan = plan_dead_code_cleanup(
            app_dir,
            flag_name,
            winning_variant,
            known_variants=known_variants,
        )
        verify_plan_clears_references(plan)

        stub_report = EvaluationReport(
            experiment_id=experiment_id,
            feature_name=flag_name,
            verdict=Verdict.SHIP_READY,
            srm_p_value=None,
            winning_variant=winning_variant,
            winning_variant_id=winning_variant_id,
            goal_metrics=[],
            guardrail_metrics=[],
            reasons=[],
        )

        if not apply_changes:
            branch_name, commit_sha, pr_url, pr_payload = create_cleanup_branch_and_pr(
                repo_root=repo_root,
                report=stub_report,
                plan=plan,
                base_branch=base_branch,
                skip_pr=True,
                dry_run=True,
            )
            return {
                "flag_name": flag_name,
                "winning_variant": winning_variant,
                "dry_run": True,
                "applied": False,
                "modified_files": sorted(plan.modified_files),
                "deleted_files": sorted(plan.deleted_files),
                "remaining_references": 0,
                "diff": plan.diff_preview,
                "branch_name": branch_name,
                "commit_sha": commit_sha,
                "pr_url": pr_url,
                "pr_payload": pr_payload,
            }

        remaining_refs = apply_dead_code_cleanup(plan)
        build_passed, tests_passed = run_app_build_and_tests(app_dir)

        if commit_changes or create_pr:
            branch_name, commit_sha, pr_url, pr_payload = create_cleanup_branch_and_pr(
                repo_root=repo_root,
                report=stub_report,
                plan=plan,
                base_branch=base_branch,
                skip_pr=not create_pr,
                dry_run=False,
            )
        else:
            branch_name, commit_sha, pr_url, pr_payload = create_cleanup_branch_and_pr(
                repo_root=repo_root,
                report=stub_report,
                plan=plan,
                base_branch=base_branch,
                skip_pr=True,
                dry_run=True,
            )
            pr_payload["build_passed"] = build_passed
            pr_payload["tests_passed"] = tests_passed
            pr_payload["mode"] = "applied-no-commit"

        return {
            "flag_name": flag_name,
            "winning_variant": winning_variant,
            "dry_run": False,
            "applied": True,
            "modified_files": sorted(plan.modified_files),
            "deleted_files": sorted(plan.deleted_files),
            "remaining_references": remaining_refs,
            "build_passed": build_passed,
            "tests_passed": tests_passed,
            "diff": plan.diff_preview,
            "branch_name": branch_name,
            "commit_sha": commit_sha,
            "pr_url": pr_url,
            "pr_payload": pr_payload,
        }

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        extra_secrets = [arguments.get("env_key")] if isinstance(arguments.get("env_key"), str) else []
        redactor = _build_redactor(extra_secrets=extra_secrets)

        try:
            if name == "statguard_inspect_experiment":
                result = self._tool_inspect_experiment(arguments)
            elif name == "statguard_evaluate_gate":
                result = self._tool_evaluate_gate(arguments)
            elif name == "statguard_promote_winner":
                result = self._tool_promote_winner(arguments)
            elif name == "statguard_cleanup_flag_debt":
                result = self._tool_cleanup_flag_debt(arguments)
            else:
                raise RefusalError("UNKNOWN_TOOL", f"Unknown tool '{name}'.")
            return _redact_obj(result, redactor), False
        except RefusalError as exc:
            err_payload = {
                "error": "RefusalError",
                "code": exc.code,
                "message": redactor.redact(str(exc)),
                **exc.details,
            }
            return _redact_obj(err_payload, redactor), True
        except (StatGuardError, JanitorError) as exc:
            err_payload = {
                "error": type(exc).__name__,
                "code": "TOOL_ERROR",
                "message": redactor.redact(str(exc)),
            }
            return _redact_obj(err_payload, redactor), True
        except Exception as exc:  # pragma: no cover - defensive safety net
            err_payload = {
                "error": type(exc).__name__,
                "code": "INTERNAL_ERROR",
                "message": redactor.redact(str(exc)),
            }
            return _redact_obj(err_payload, redactor), True

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return {
                "jsonrpc": "2.0",
                "id": message.get("id") if isinstance(message, dict) else None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }

        method = message.get("method")
        if not isinstance(method, str) or not method:
            return {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "error": {"code": -32600, "message": "Invalid Request: missing method"},
            }

        has_id = "id" in message
        req_id = message.get("id")
        params = message.get("params")

        # JSON-RPC 2.0 notifications omit "id" (or use MCP notifications/* prefix)
        if not has_id or method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_version = None
            if isinstance(params, dict):
                client_version = params.get("protocolVersion")
            negotiated_version = (
                client_version
                if isinstance(client_version, str) and client_version in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": negotiated_version,
                    "capabilities": {
                        "tools": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": MCP_SERVER_NAME,
                        "version": MCP_SERVER_VERSION,
                    },
                    "instructions": (
                        "StatGuard enforces Bayesian release gates (SRM, minimum sample floor, "
                        "95% credible interval, and guardrails) and requires explicit human approval "
                        "(human_approved=true and approval_token='APPROVE') before promoting any winner."
                    ),
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": self.list_tools()},
            }

        if method == "tools/call":
            if not isinstance(params, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid params: expected object"},
                }
            tool_name = params.get("name")
            arguments = params.get("arguments", {})
            if not isinstance(tool_name, str) or tool_name not in self._tool_names:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {tool_name!r}"},
                }
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid params: 'arguments' must be an object"},
                }

            payload, is_error = self.call_tool(tool_name, arguments)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(payload, indent=2),
                        }
                    ],
                    "isError": is_error,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def handle_raw_line(self, raw_line: str) -> str | None:
        stripped = raw_line.strip()
        if not stripped:
            return None
        try:
            msg = json.loads(stripped)
        except json.JSONDecodeError:
            return json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }
            )
        resp = self.handle_message(msg)
        return json.dumps(resp) if resp is not None else None

    def serve(
        self,
        *,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> int:
        """Run the newline-delimited JSON-RPC 2.0 MCP stdio loop until EOF."""
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout

        while True:
            line = in_stream.readline()
            if line == "":
                break
            response_text = self.handle_raw_line(line)
            if response_text is not None:
                out_stream.write(response_text + "\n")
                out_stream.flush()
        return EXIT_OK


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="statguard-mcp",
        description="StatGuard JSON-RPC 2.0 MCP stdio server",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print server name and version and exit",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.version:
        print(f"{MCP_SERVER_NAME} {MCP_SERVER_VERSION}")
        return EXIT_OK
    server = StatGuardMCPServer()
    return server.serve()


if __name__ == "__main__":
    sys.exit(main())
