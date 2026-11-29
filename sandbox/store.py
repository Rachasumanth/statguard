"""In-memory and optional JSON-backed state store for the Flagsmith Sandbox.

WHY: Lets judges, CI, and offline tests run deterministic Flagsmith API/SDK flows
(SHA-256 identity bucketing, `$flag_exposure` dedupe + variant-flip quarantine,
5-minute refresh 429 cooldown parity, and preseeded `mirage`/`guardrail`/`srm`/`converged`
scenarios) without polluting live Flagsmith Cloud experiment statistics.
"""

from __future__ import annotations

import json
import math
import os
import secrets
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sandbox.stats import (
    CONTROL_VARIANT_KEY,
    EXPOSURE_EVENT_NAME,
    EXPOSURE_HOURLY_BUCKET_MAX_WINDOW,
    EXPOSURES_REFRESH_MIN_INTERVAL,
    MAX_EVENT_AGE_DAYS,
    MAX_EVENT_NAME_CHARS,
    MAX_FUTURE_SKEW_HOURS,
    MAX_METADATA_BYTES,
    MAX_TRAITS_BYTES,
    MAX_VALUE_BYTES,
    MIN_TIMESTAMP_MS,
    RESULTS_REFRESH_MIN_INTERVAL,
    SRM_MIN_TOTAL_IDENTITIES,
    VariantStats,
    hashed_percentage_sha256,
    infer_metric_variants,
    srm_p_value,
)

DEFAULT_CLIENT_KEY = "fs_sandbox_client_key"
DEFAULT_SERVER_KEY = "ser.fs_sandbox_server_key"
DEFAULT_ADMIN_TOKEN = "fs_sandbox_admin_token"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _bucket_dt(ts_ms: int, granularity: str) -> datetime:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    if granularity == "hour":
        return dt.replace(minute=0, second=0, microsecond=0)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


class SandboxAPIError(Exception):
    """Structured HTTP error matching DRF / Flagsmith responses."""

    def __init__(
        self,
        status_code: int,
        detail: str | dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.payload = {"detail": detail} if isinstance(detail, str) else detail
        self.headers = headers or {}


@dataclass
class MVOption:
    id: int
    feature_id: int
    type: str = "unicode"
    string_value: str | None = None
    integer_value: int | None = None
    boolean_value: bool | None = None
    default_percentage_allocation: float = 0.0
    key: str = ""

    def scalar_value(self) -> Any:
        if self.type == "int":
            return self.integer_value
        if self.type == "bool":
            return self.boolean_value
        return self.string_value

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "string_value": self.string_value,
            "integer_value": self.integer_value,
            "boolean_value": self.boolean_value,
            "default_percentage_allocation": self.default_percentage_allocation,
            "key": self.key,
            "feature": self.feature_id,
        }


@dataclass
class Feature:
    id: int
    project_id: int
    name: str
    description: str = ""
    initial_value: str | None = None
    default_enabled: bool = False
    is_archived: bool = False
    type: str = "STANDARD"
    multivariate_options: list[MVOption] = field(default_factory=list)
    env_enabled: bool = False
    env_value: Any = None
    env_allocations: dict[int, float] = field(default_factory=dict)

    def value_type_label(self) -> str:
        if isinstance(self.env_value, bool):
            return "boolean"
        if isinstance(self.env_value, int):
            return "integer"
        return "string"

    def to_admin_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "description": self.description,
            "num_segment_overrides": 0,
            "num_identity_overrides": 0,
            "lifecycle_stage": "",
            "code_references_counts": [],
            "environment_feature_state": {
                "enabled": self.env_enabled,
                "feature_state_value": self.env_value,
            },
            "segment_feature_state": None,
            "initial_value": self.initial_value,
            "default_enabled": self.default_enabled,
            "is_archived": self.is_archived,
            "multivariate_options": [o.to_dict() for o in self.multivariate_options],
        }

    def to_experiment_feature_dict(self) -> dict[str, Any]:
        opts = []
        for o in self.multivariate_options:
            d = o.to_dict()
            if o.id in self.env_allocations:
                d["default_percentage_allocation"] = self.env_allocations[o.id]
            opts.append(d)
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "initial_value": self.initial_value,
            "multivariate_options": opts,
        }


@dataclass
class Metric:
    id: int
    environment_key: str
    name: str
    description: str
    aggregation: str
    direction: str
    definition: dict[str, Any]
    created_at: str
    updated_at: str

    def to_dict(self, experiments: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "aggregation": self.aggregation,
            "direction": self.direction,
            "definition": self.definition,
            "experiments": experiments if experiments is not None else [],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class ExperimentMetricLink:
    id: int
    metric_id: int
    expected_direction: str
    created_at: str


@dataclass
class Experiment:
    id: int
    environment_key: str
    feature_id: int
    name: str
    hypothesis: str
    status: str
    metrics: list[ExperimentMetricLink]
    rollout: dict[str, Any]
    created_at: str
    updated_at: str
    started_at: str | None = None
    ended_at: str | None = None
    rollout_decision: str | None = None
    rollout_variant: int | None = None
    results_cache: dict[str, Any] | None = None
    exposures_cache: dict[str, Any] | None = None
    results_refresh_requested_at: str | None = None
    exposures_refresh_requested_at: str | None = None

    def is_results_final(self) -> bool:
        return bool(
            self.ended_at
            and self.results_cache
            and self.results_cache.get("as_of")
            and self.results_cache["as_of"] >= self.ended_at
        )

    def is_exposures_final(self) -> bool:
        return bool(
            self.ended_at
            and self.exposures_cache
            and self.exposures_cache.get("as_of")
            and self.exposures_cache["as_of"] >= self.ended_at
        )


@dataclass
class StoredEvent:
    environment_key: str
    event: str
    feature_name: str | None
    identifier: str
    value: Any
    traits: dict[str, Any] | None
    metadata: Any
    timestamp_ms: int
    collected_at: str


class SandboxStore:
    """Thread-safe Flagsmith-compatible in-memory/file-backed store."""

    def __init__(
        self,
        *,
        state_dir: Path | None = None,
        preseed_experiment: bool = False,
        rate_limit_enabled: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self.state_dir = state_dir
        self.default_preseed = preseed_experiment
        self.rate_limit_enabled = rate_limit_enabled
        self._init_empty(preseed=preseed_experiment)
        if self.state_dir is not None:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            state_file = self.state_dir / "sandbox_state.json"
            if state_file.exists():
                self._load_from_disk(state_file)
            else:
                self._save_to_disk()

    def _init_empty(self, *, preseed: bool) -> None:
        now_iso = _iso(_utc_now()) or "2026-11-28T00:00:00Z"
        self.organisations = [{"id": 1, "name": "StatGuard Org", "created_date": now_iso}]
        self.projects = [
            {
                "id": 1,
                "name": "Workspace Sandbox",
                "organisation": 1,
                "use_edge_identities": False,
                "created_date": now_iso,
            }
        ]
        self.environments = [
            {
                "id": 1,
                "name": "Development",
                "api_key": DEFAULT_CLIENT_KEY,
                "project": 1,
                "description": "Local Flagsmith Sandbox Environment",
                "use_v2_feature_versioning": False,
                "hide_disabled_flags": False,
                "allow_client_traits": True,
            }
        ]
        self.server_keys = [
            {
                "id": 1,
                "key": DEFAULT_SERVER_KEY,
                "name": "sandbox-server-key",
                "active": True,
                "created_at": now_iso,
                "expires_at": None,
            }
        ]
        self.warehouse_created_at = now_iso
        self.features: dict[int, Feature] = {}
        self.metrics: dict[int, Metric] = {}
        self.experiments: dict[int, Experiment] = {}
        self.identities: dict[str, dict[str, Any]] = {}
        self.events: list[StoredEvent] = []
        self._next_feature_id = 1
        self._next_mv_id = 1
        self._next_metric_id = 1
        self._next_exp_metric_id = 1
        self._next_experiment_id = 1

        if preseed:
            self._preseed_default_experiment()

    def _save_to_disk(self) -> None:
        if self.state_dir is None:
            return
        payload = {
            "organisations": self.organisations,
            "projects": self.projects,
            "environments": self.environments,
            "server_keys": self.server_keys,
            "warehouse_created_at": self.warehouse_created_at,
            "features": {str(k): asdict(v) for k, v in self.features.items()},
            "metrics": {str(k): asdict(v) for k, v in self.metrics.items()},
            "experiments": {str(k): asdict(v) for k, v in self.experiments.items()},
            "identities": self.identities,
            "events": [asdict(e) for e in self.events],
            "counters": {
                "feature": self._next_feature_id,
                "mv": self._next_mv_id,
                "metric": self._next_metric_id,
                "exp_metric": self._next_exp_metric_id,
                "experiment": self._next_experiment_id,
            },
        }
        target = self.state_dir / "sandbox_state.json"
        tmp = self.state_dir / f".sandbox_state.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        try:
            with tmp.open("w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, indent=2))
                handle.flush()
                os.fsync(handle.fileno())
            tmp.replace(target)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _load_from_disk(self, state_file: Path) -> None:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        self.organisations = data["organisations"]
        self.projects = data["projects"]
        self.environments = data["environments"]
        self.server_keys = data["server_keys"]
        self.warehouse_created_at = data["warehouse_created_at"]
        self.features = {}
        for k, raw in data["features"].items():
            opts = [MVOption(**o) for o in raw.pop("multivariate_options", [])]
            allocs = {int(ak): float(av) for ak, av in raw.pop("env_allocations", {}).items()}
            self.features[int(k)] = Feature(**raw, multivariate_options=opts, env_allocations=allocs)
        self.metrics = {int(k): Metric(**v) for k, v in data["metrics"].items()}
        self.experiments = {}
        for k, raw in data["experiments"].items():
            links = [ExperimentMetricLink(**m) for m in raw.pop("metrics", [])]
            self.experiments[int(k)] = Experiment(**raw, metrics=links)
        self.identities = data["identities"]
        self.events = [StoredEvent(**e) for e in data["events"]]
        counters = data["counters"]
        self._next_feature_id = counters["feature"]
        self._next_mv_id = counters["mv"]
        self._next_metric_id = counters["metric"]
        self._next_exp_metric_id = counters["exp_metric"]
        self._next_experiment_id = counters["experiment"]

    # ------------------------------------------------------------------
    # Lookup helpers
    # ------------------------------------------------------------------

    def resolve_env_key(self, env_key: str) -> str:
        if env_key == DEFAULT_SERVER_KEY:
            return DEFAULT_CLIENT_KEY
        for env in self.environments:
            if env["api_key"] == env_key:
                return env["api_key"]
        raise SandboxAPIError(404, f"Environment {env_key!r} not found.")

    def get_environment(self, env_key: str) -> dict[str, Any]:
        canonical = self.resolve_env_key(env_key)
        return next(e for e in self.environments if e["api_key"] == canonical)

    def _get_project(self, project_id: int) -> dict[str, Any]:
        for proj in self.projects:
            if proj["id"] == project_id:
                return proj
        raise SandboxAPIError(404, f"Project {project_id} not found.")

    def _get_feature(self, project_id: int, feature_id: int) -> Feature:
        self._get_project(project_id)
        feat = self.features.get(feature_id)
        if feat is None or feat.project_id != project_id:
            raise SandboxAPIError(404, f"Feature {feature_id} not found.")
        return feat

    def _get_experiment(self, env_key: str, experiment_id: int) -> Experiment:
        canonical = self.resolve_env_key(env_key)
        exp = self.experiments.get(experiment_id)
        if exp is None or exp.environment_key != canonical:
            raise SandboxAPIError(404, f"Experiment {experiment_id} not found.")
        return exp

    def _active_experiment_for_feature(self, env_key: str, feature_id: int) -> Experiment | None:
        for exp in self.experiments.values():
            if (
                exp.environment_key == env_key
                and exp.feature_id == feature_id
                and exp.status == "running"
            ):
                return exp
        return None

    # ------------------------------------------------------------------
    # Features & MV Options
    # ------------------------------------------------------------------

    def list_features(
        self,
        project_id: int,
        *,
        is_archived: bool | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            self._get_project(project_id)
            out = []
            for feat in sorted(self.features.values(), key=lambda f: f.id):
                if feat.project_id != project_id:
                    continue
                if is_archived is not None and feat.is_archived != is_archived:
                    continue
                if search and search.lower() not in feat.name.lower():
                    continue
                out.append(feat.to_admin_dict())
            return out

    def create_feature(self, project_id: int, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._get_project(project_id)
            name = str(body.get("name", "")).strip()
            if not name:
                raise SandboxAPIError(400, {"name": ["This field is required."]})
            if any(f.project_id == project_id and f.name == name for f in self.features.values()):
                raise SandboxAPIError(400, {"name": ["Feature with this name already exists."]})
            fid = self._next_feature_id
            self._next_feature_id += 1
            initial_value = body.get("initial_value")
            default_enabled = bool(body.get("default_enabled", False))
            feat = Feature(
                id=fid,
                project_id=project_id,
                name=name,
                description=str(body.get("description") or ""),
                initial_value=initial_value,
                default_enabled=default_enabled,
                is_archived=bool(body.get("is_archived", False)),
                type="STANDARD",
                env_enabled=default_enabled,
                env_value=initial_value,
            )
            for opt_in in body.get("multivariate_options") or []:
                self._add_mv_option_locked(feat, opt_in)
            self.features[fid] = feat
            self._save_to_disk()
            return feat.to_admin_dict()

    def get_feature(self, project_id: int, feature_id: int) -> dict[str, Any]:
        with self._lock:
            return self._get_feature(project_id, feature_id).to_admin_dict()

    def update_feature(self, project_id: int, feature_id: int, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            feat = self._get_feature(project_id, feature_id)
            if "description" in body and body["description"] is not None:
                feat.description = str(body["description"])
            if "is_archived" in body and body["is_archived"] is not None:
                feat.is_archived = bool(body["is_archived"])
            self._save_to_disk()
            return feat.to_admin_dict()

    def delete_feature(self, project_id: int, feature_id: int) -> None:
        with self._lock:
            self._get_feature(project_id, feature_id)
            del self.features[feature_id]
            self._save_to_disk()

    def _add_mv_option_locked(self, feat: Feature, body: dict[str, Any]) -> MVOption:
        oid = self._next_mv_id
        self._next_mv_id += 1
        opt_type = body.get("type") or "unicode"
        weight = float(body.get("default_percentage_allocation") or 0.0)
        opt = MVOption(
            id=oid,
            feature_id=feat.id,
            type=opt_type,
            string_value=body.get("string_value"),
            integer_value=body.get("integer_value"),
            boolean_value=body.get("boolean_value"),
            default_percentage_allocation=weight,
            key=str(body.get("key") or ""),
        )
        feat.multivariate_options.append(opt)
        feat.type = "MULTIVARIATE"
        feat.env_allocations[oid] = weight
        return opt

    def create_mv_option(self, project_id: int, feature_id: int, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            feat = self._get_feature(project_id, feature_id)
            opt = self._add_mv_option_locked(feat, body)
            self._save_to_disk()
            return opt.to_dict()

    def update_mv_option(
        self, project_id: int, feature_id: int, option_id: int, body: dict[str, Any]
    ) -> dict[str, Any]:
        with self._lock:
            feat = self._get_feature(project_id, feature_id)
            opt = next((o for o in feat.multivariate_options if o.id == option_id), None)
            if opt is None:
                raise SandboxAPIError(404, f"Multivariate option {option_id} not found.")
            for field_name in ("type", "string_value", "integer_value", "boolean_value", "key"):
                if field_name in body and body[field_name] is not None:
                    setattr(opt, field_name, body[field_name])
            if "default_percentage_allocation" in body and body["default_percentage_allocation"] is not None:
                w = float(body["default_percentage_allocation"])
                opt.default_percentage_allocation = w
                feat.env_allocations[opt.id] = w
            self._save_to_disk()
            return opt.to_dict()

    def delete_mv_option(self, project_id: int, feature_id: int, option_id: int) -> None:
        with self._lock:
            feat = self._get_feature(project_id, feature_id)
            idx = next((i for i, o in enumerate(feat.multivariate_options) if o.id == option_id), None)
            if idx is None:
                raise SandboxAPIError(404, f"Multivariate option {option_id} not found.")
            feat.multivariate_options.pop(idx)
            feat.env_allocations.pop(option_id, None)
            if not feat.multivariate_options:
                feat.type = "STANDARD"
            self._save_to_disk()

    def list_feature_states(self, env_id: int, feature_id: int) -> list[dict[str, Any]]:
        with self._lock:
            feat = self.features.get(feature_id)
            if feat is None:
                return []
            val_type = feat.value_type_label()
            typed_val = {
                "type": {"string": "unicode", "integer": "int", "boolean": "bool"}[val_type],
                "string_value": feat.env_value if val_type == "string" else None,
                "integer_value": feat.env_value if val_type == "integer" else None,
                "boolean_value": feat.env_value if val_type == "boolean" else None,
            }
            return [
                {
                    "id": feat.id,
                    "enabled": feat.env_enabled,
                    "feature_segment": None,
                    "identity": None,
                    "feature_state_value": typed_val,
                    "multivariate_feature_state_values": [
                        {"multivariate_feature_option": oid, "percentage_allocation": alloc}
                        for oid, alloc in feat.env_allocations.items()
                    ],
                }
            ]

    def update_flag_future(self, env_key: str, feature_id: int, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            env = self.get_environment(env_key)
            feat = self._get_feature(env["project"], feature_id)
            if env_def := body.get("environment_default"):
                if "enabled" in env_def and env_def["enabled"] is not None:
                    feat.env_enabled = bool(env_def["enabled"])
                if val := env_def.get("value"):
                    raw_val = val.get("value")
                    t = val.get("type", "string")
                    if t == "boolean":
                        feat.env_value = str(raw_val).lower() == "true"
                    elif t == "integer":
                        try:
                            feat.env_value = int(raw_val)
                        except (TypeError, ValueError) as exc:
                            raise SandboxAPIError(400, {"value": [f"Invalid integer value: {raw_val!r}"]}) from exc
                    else:
                        feat.env_value = raw_val
                if "variants" in env_def:
                    for v in env_def["variants"]:
                        feat.env_allocations[int(v["id"])] = float(v["weight"])
            self._save_to_disk()
            return {
                "environment_default": {
                    "enabled": feat.env_enabled,
                    "value": {"type": feat.value_type_label(), "value": str(feat.env_value)},
                    "variants": [
                        {"id": oid, "weight": w} for oid, w in feat.env_allocations.items()
                    ],
                },
                "segment_overrides": [],
            }

    # ------------------------------------------------------------------
    # Warehouse Connections & Metrics
    # ------------------------------------------------------------------

    def list_warehouse_connections(self, env_key: str) -> list[dict[str, Any]]:
        with self._lock:
            canonical = self.resolve_env_key(env_key)
            env_events = [e for e in self.events if e.environment_key == canonical]
            unique_names = {e.event for e in env_events}
            last_ts = max((e.timestamp_ms for e in env_events), default=None)
            last_iso = (
                _iso(datetime.fromtimestamp(last_ts / 1000.0, tz=timezone.utc))
                if last_ts is not None
                else None
            )
            return [
                {
                    "id": 1,
                    "warehouse_type": "flagsmith",
                    "status": "connected",
                    "status_detail": None,
                    "name": "Flagsmith database - Development",
                    "config": {"is_flagsmith_database": True},
                    "created_at": self.warehouse_created_at,
                    "total_events_received": len(env_events),
                    "unique_events_count": len(unique_names),
                    "last_event_received_at": last_iso,
                }
            ]

    def list_warehouse_events(self, env_key: str) -> dict[str, Any]:
        with self._lock:
            canonical = self.resolve_env_key(env_key)
            names = sorted({e.event for e in self.events if e.environment_key == canonical})
            return {"events": names, "is_truncated": False}

    def list_metrics(self, env_key: str, *, q: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            canonical = self.resolve_env_key(env_key)
            out = []
            for m in sorted(self.metrics.values(), key=lambda x: x.id):
                if m.environment_key != canonical:
                    continue
                if q and q.lower() not in m.name.lower():
                    continue
                linked = [
                    {"id": exp.id, "name": exp.name, "status": exp.status}
                    for exp in self.experiments.values()
                    if any(link.metric_id == m.id for link in exp.metrics)
                ]
                out.append(m.to_dict(linked))
            return out

    def create_metric(self, env_key: str, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            canonical = self.resolve_env_key(env_key)
            name = str(body.get("name", "")).strip()
            definition = body.get("definition")
            if not name:
                raise SandboxAPIError(400, {"name": ["This field is required."]})
            if not isinstance(definition, dict) or not definition.get("event"):
                raise SandboxAPIError(400, {"definition": ["Valid metric definition with event is required."]})
            mid = self._next_metric_id
            self._next_metric_id += 1
            now_iso = _iso(_utc_now()) or ""
            metric = Metric(
                id=mid,
                environment_key=canonical,
                name=name,
                description=str(body.get("description") or ""),
                aggregation=str(body.get("aggregation") or "occurrence"),
                direction=str(body.get("direction") or "up"),
                definition={"version": int(definition.get("version", 1)), "event": str(definition["event"])},
                created_at=now_iso,
                updated_at=now_iso,
            )
            self.metrics[mid] = metric
            self._save_to_disk()
            return metric.to_dict([])

    def get_metric(self, env_key: str, metric_id: int) -> dict[str, Any]:
        with self._lock:
            canonical = self.resolve_env_key(env_key)
            m = self.metrics.get(metric_id)
            if m is None or m.environment_key != canonical:
                raise SandboxAPIError(404, f"Metric {metric_id} not found.")
            return m.to_dict([])

    def update_metric(self, env_key: str, metric_id: int, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            canonical = self.resolve_env_key(env_key)
            m = self.metrics.get(metric_id)
            if m is None or m.environment_key != canonical:
                raise SandboxAPIError(404, f"Metric {metric_id} not found.")
            for attr in ("name", "description", "aggregation", "direction"):
                if attr in body and body[attr] is not None:
                    setattr(m, attr, str(body[attr]))
            if "definition" in body and isinstance(body["definition"], dict):
                m.definition = body["definition"]
            m.updated_at = _iso(_utc_now()) or m.updated_at
            self._save_to_disk()
            return m.to_dict([])

    def delete_metric(self, env_key: str, metric_id: int) -> None:
        with self._lock:
            canonical = self.resolve_env_key(env_key)
            m = self.metrics.get(metric_id)
            if m is None or m.environment_key != canonical:
                raise SandboxAPIError(404, f"Metric {metric_id} not found.")
            if any(
                exp.status != "completed" and any(link.metric_id == metric_id for link in exp.metrics)
                for exp in self.experiments.values()
            ):
                raise SandboxAPIError(
                    409,
                    "Cannot delete a metric attached to an active experiment. Detach it or complete the experiment first.",
                )
            del self.metrics[metric_id]
            self._save_to_disk()

    # ------------------------------------------------------------------
    # Experiments Lifecycle
    # ------------------------------------------------------------------

    def _serialize_experiment(self, exp: Experiment, *, detail: bool = False) -> dict[str, Any]:
        feat = self.features[exp.feature_id]
        metrics_out = []
        for link in exp.metrics:
            m = self.metrics[link.metric_id]
            metrics_out.append(
                {
                    "id": link.id,
                    "metric": link.metric_id,
                    "metric_name": m.name,
                    "aggregation": m.aggregation,
                    "direction": m.direction,
                    "expected_direction": link.expected_direction,
                    "created_at": link.created_at,
                }
            )
        payload: dict[str, Any] = {
            "id": exp.id,
            "feature": feat.to_experiment_feature_dict(),
            "name": exp.name,
            "hypothesis": exp.hypothesis,
            "status": exp.status,
            "metrics": metrics_out,
            "created_at": exp.created_at,
            "updated_at": exp.updated_at,
            "started_at": exp.started_at,
            "ended_at": exp.ended_at,
            "rollout_decision": exp.rollout_decision,
            "rollout_variant": exp.rollout_variant,
        }
        if detail:
            payload["experiment_rollout"] = exp.rollout
        return payload

    def list_experiments(
        self, env_key: str, *, statuses: list[str] | None = None, q: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            canonical = self.resolve_env_key(env_key)
            all_exps = [e for e in self.experiments.values() if e.environment_key == canonical]
            if q:
                ql = q.lower()
                all_exps = [
                    e
                    for e in all_exps
                    if ql in e.name.lower() or ql in self.features[e.feature_id].name.lower()
                ]
            status_counts = {
                s: sum(1 for e in all_exps if e.status == s)
                for s in ("created", "running", "paused", "completed")
            }
            filtered = [e for e in all_exps if not statuses or e.status in statuses]
            filtered.sort(key=lambda e: e.id, reverse=True)
            items = [self._serialize_experiment(e, detail=False) for e in filtered]
            return {
                "count": len(items),
                "next": None,
                "previous": None,
                "results": items,
                "status_counts": status_counts,
            }

    def create_experiment(self, env_key: str, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            canonical = self.resolve_env_key(env_key)
            env = self.get_environment(canonical)
            feature_id = body.get("feature")
            if not isinstance(feature_id, int) or feature_id not in self.features:
                raise SandboxAPIError(400, {"feature": ["Valid feature ID is required."]})
            feat = self.features[feature_id]
            if feat.project_id != env["project"]:
                raise SandboxAPIError(400, {"feature": ["Feature does not belong to this project."]})
            if feat.type != "MULTIVARIATE":
                raise SandboxAPIError(400, {"feature": ["Experiments can only be created for multivariate flags."]})
            if any(
                e.environment_key == canonical and e.feature_id == feature_id and e.status != "completed"
                for e in self.experiments.values()
            ):
                raise SandboxAPIError(409, "An active experiment already exists for this feature.")

            rollout = body.get("experiment_rollout")
            if not isinstance(rollout, dict):
                raise SandboxAPIError(400, {"experiment_rollout": ["This field is required."]})

            now_iso = _iso(_utc_now()) or ""
            links: list[ExperimentMetricLink] = []
            seen_metrics: set[int] = set()
            for entry in body.get("metrics") or []:
                mid = int(entry["metric"])
                if mid in seen_metrics:
                    raise SandboxAPIError(400, {"metrics": ["Metric can only be attached once per experiment."]})
                if mid not in self.metrics or self.metrics[mid].environment_key != canonical:
                    raise SandboxAPIError(400, {"metrics": [f"Metric {mid} does not belong to environment."]})
                seen_metrics.add(mid)
                em_id = self._next_exp_metric_id
                self._next_exp_metric_id += 1
                links.append(
                    ExperimentMetricLink(
                        id=em_id,
                        metric_id=mid,
                        expected_direction=str(entry["expected_direction"]),
                        created_at=now_iso,
                    )
                )

            eid = self._next_experiment_id
            self._next_experiment_id += 1
            exp = Experiment(
                id=eid,
                environment_key=canonical,
                feature_id=feature_id,
                name=str(body.get("name") or f"Experiment {eid}"),
                hypothesis=str(body.get("hypothesis") or ""),
                status="created",
                metrics=links,
                rollout={
                    "enabled": bool(rollout.get("enabled", True)),
                    "rollout_percentage": float(rollout.get("rollout_percentage", 100.0)),
                    "feature_state_value": rollout.get(
                        "feature_state_value", {"type": "string", "value": feat.initial_value or ""}
                    ),
                    "multivariate_feature_state_values": list(
                        rollout.get("multivariate_feature_state_values") or []
                    ),
                    "audience": rollout.get("audience") or {"match": "any", "segment_ids": []},
                },
                created_at=now_iso,
                updated_at=now_iso,
            )
            self.experiments[eid] = exp
            self._save_to_disk()
            return {
                "id": exp.id,
                "feature": exp.feature_id,
                "name": exp.name,
                "hypothesis": exp.hypothesis,
                "status": exp.status,
                "created_at": exp.created_at,
                "updated_at": exp.updated_at,
                "started_at": exp.started_at,
                "ended_at": exp.ended_at,
                "rollout_decision": exp.rollout_decision,
                "rollout_variant": exp.rollout_variant,
            }

    def get_experiment(self, env_key: str, experiment_id: int) -> dict[str, Any]:
        with self._lock:
            return self._serialize_experiment(self._get_experiment(env_key, experiment_id), detail=True)

    def update_experiment(self, env_key: str, experiment_id: int, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            exp = self._get_experiment(env_key, experiment_id)
            if "name" in body and body["name"] is not None:
                exp.name = str(body["name"])
            if "hypothesis" in body and body["hypothesis"] is not None:
                exp.hypothesis = str(body["hypothesis"])
            exp.updated_at = _iso(_utc_now()) or exp.updated_at
            self._save_to_disk()
            return self._serialize_experiment(exp, detail=False)

    def delete_experiment(self, env_key: str, experiment_id: int) -> None:
        with self._lock:
            exp = self._get_experiment(env_key, experiment_id)
            if exp.status == "running":
                raise SandboxAPIError(400, "Cannot delete a running experiment. Pause or complete it first.")
            del self.experiments[experiment_id]
            self._save_to_disk()

    def start_experiment(self, env_key: str, experiment_id: int) -> dict[str, Any]:
        with self._lock:
            exp = self._get_experiment(env_key, experiment_id)
            if exp.status not in ("created", "paused"):
                raise SandboxAPIError(400, "Unable to transition experiment status.")
            now_iso = _iso(_utc_now()) or ""
            exp.status = "running"
            if not exp.started_at:
                exp.started_at = now_iso
            exp.updated_at = now_iso
            exp.rollout["enabled"] = True
            self._save_to_disk()
            return self._serialize_experiment(exp, detail=False)

    def pause_experiment(self, env_key: str, experiment_id: int) -> dict[str, Any]:
        with self._lock:
            exp = self._get_experiment(env_key, experiment_id)
            if exp.status != "running":
                raise SandboxAPIError(400, "Unable to transition experiment status.")
            exp.status = "paused"
            exp.updated_at = _iso(_utc_now()) or exp.updated_at
            self._save_to_disk()
            return self._serialize_experiment(exp, detail=False)

    def complete_experiment(self, env_key: str, experiment_id: int, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            exp = self._get_experiment(env_key, experiment_id)
            if exp.status not in ("running", "paused"):
                raise SandboxAPIError(400, "Unable to transition experiment status.")
            decision = body.get("rollout_decision")
            rollout_variant = body.get("rollout_variant")
            if decision not in ("control", "variant", "disable"):
                raise SandboxAPIError(400, {"rollout_decision": ["Invalid rollout decision."]})

            feat = self.features[exp.feature_id]
            if decision == "variant":
                if rollout_variant is None:
                    raise SandboxAPIError(400, {"rollout_variant": ["Required when rolling out a variant."]})
                opt = next((o for o in feat.multivariate_options if o.id == int(rollout_variant)), None)
                if opt is None:
                    raise SandboxAPIError(400, {"rollout_variant": ["Variant not found for the experiment's feature."]})
                rollout_variant = opt.id
                feat.env_enabled = True
                feat.env_value = feat.initial_value
                for o in feat.multivariate_options:
                    feat.env_allocations[o.id] = 100.0 if o.id == opt.id else 0.0
            else:
                if rollout_variant is not None:
                    raise SandboxAPIError(400, {"rollout_variant": ["Only allowed when rolling out a variant."]})
                if decision == "disable":
                    feat.env_enabled = False
                else:
                    feat.env_enabled = True
                    feat.env_value = feat.initial_value
                    for o in feat.multivariate_options:
                        feat.env_allocations[o.id] = 0.0

            now = _utc_now()
            now_iso = _iso(now) or ""
            exp.status = "completed"
            exp.ended_at = now_iso
            exp.updated_at = now_iso
            exp.rollout_decision = decision
            exp.rollout_variant = rollout_variant
            exp.rollout["enabled"] = False
            # Compute final snapshots on completion matching Flagsmith behavior.
            self._compute_results_locked(exp, as_of=now)
            self._compute_exposures_locked(exp, as_of=now)
            self._save_to_disk()
            return self._serialize_experiment(exp, detail=False)

    def update_rollout(self, env_key: str, experiment_id: int, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            exp = self._get_experiment(env_key, experiment_id)
            if exp.status == "completed":
                raise SandboxAPIError(400, "Cannot change the rollout of a completed experiment.")
            for key in ("enabled", "rollout_percentage", "feature_state_value", "multivariate_feature_state_values", "audience"):
                if key in body and body[key] is not None:
                    exp.rollout[key] = body[key]
            exp.updated_at = _iso(_utc_now()) or exp.updated_at
            self._save_to_disk()
            return self._serialize_experiment(exp, detail=False)

    # ------------------------------------------------------------------
    # Results & Exposures Computation
    # ------------------------------------------------------------------

    def _expected_shares(self, exp: Experiment) -> dict[str, float]:
        feat = self.features[exp.feature_id]
        shares: dict[str, float] = {}
        allocated = 0.0
        for mv in exp.rollout.get("multivariate_feature_state_values") or []:
            oid = int(mv["multivariate_feature_option"])
            pct = float(mv["percentage_allocation"])
            opt = next((o for o in feat.multivariate_options if o.id == oid), None)
            if opt is None or not opt.key:
                return {}
            shares[opt.key] = pct / 100.0
            allocated += pct
        if not shares or allocated > 100.0:
            return {}
        shares[CONTROL_VARIANT_KEY] = (100.0 - allocated) / 100.0
        return shares

    def _window_bounds_ms(self, exp: Experiment, as_of: datetime) -> tuple[int, int, str]:
        start_dt = _parse_iso(exp.started_at) or as_of
        end_dt = _parse_iso(exp.ended_at) or as_of
        granularity = "hour" if (end_dt - start_dt) <= EXPOSURE_HOURLY_BUCKET_MAX_WINDOW else "day"
        end_ms = int(math.ceil(end_dt.timestamp() * 1000))
        return int(start_dt.timestamp() * 1000), end_ms, granularity

    def _deduped_exposures(
        self, exp: Experiment, window_start_ms: int, window_end_ms: int
    ) -> tuple[dict[str, tuple[str, int]], dict[str, tuple[str, int]]]:
        """Return (valid_by_id, quarantined_by_id) where value is (variant, first_exposure_ms)."""
        feat = self.features[exp.feature_id]
        seen: dict[str, list[tuple[str, int]]] = {}
        for ev in self.events:
            if (
                ev.environment_key == exp.environment_key
                and ev.event == EXPOSURE_EVENT_NAME
                and ev.feature_name == feat.name
                and ev.identifier
                and window_start_ms <= ev.timestamp_ms <= window_end_ms
            ):
                variant = "" if ev.value is None else str(ev.value)
                seen.setdefault(ev.identifier, []).append((variant, ev.timestamp_ms))

        valid: dict[str, tuple[str, int]] = {}
        quarantined: dict[str, tuple[str, int]] = {}
        for identifier, entries in seen.items():
            distinct_variants = {v for v, _ in entries}
            first_ts = min(ts for _, ts in entries)
            if len(distinct_variants) > 1:
                quarantined[identifier] = ("", first_ts)
            else:
                valid[identifier] = (next(iter(distinct_variants)), first_ts)
        return valid, quarantined

    def _compute_exposures_locked(self, exp: Experiment, *, as_of: datetime) -> None:
        start_ms, end_ms, granularity = self._window_bounds_ms(exp, as_of)
        valid, quarantined = self._deduped_exposures(exp, start_ms, end_ms)

        by_bucket: dict[datetime, dict[str, int]] = {}
        for variant, first_ts in valid.values():
            b = _bucket_dt(first_ts, granularity)
            counts = by_bucket.setdefault(b, {})
            counts[variant] = counts.get(variant, 0) + 1

        points = [
            {"bucket": _iso(b), "new_identities": by_bucket[b]}
            for b in sorted(by_bucket)
        ]
        exp.exposures_cache = {
            "as_of": _iso(as_of),
            "last_error_at": None,
            "refresh_requested_at": exp.exposures_refresh_requested_at or _iso(as_of),
            "payload": {
                "excluded_identities": len(quarantined),
                "timeseries": {"granularity": granularity, "points": points},
            },
        }

    def _compute_results_locked(self, exp: Experiment, *, as_of: datetime) -> None:
        start_ms, end_ms, granularity = self._window_bounds_ms(exp, as_of)
        valid, _quarantined = self._deduped_exposures(exp, start_ms, end_ms)

        exposure_counts: dict[str, int] = {}
        exposure_buckets: dict[datetime, dict[str, int]] = {}
        for variant, first_ts in valid.values():
            exposure_counts[variant] = exposure_counts.get(variant, 0) + 1
            b = _bucket_dt(first_ts, granularity)
            bmap = exposure_buckets.setdefault(b, {})
            bmap[variant] = bmap.get(variant, 0) + 1

        expected_shares = self._expected_shares(exp)
        total_exposed = sum(exposure_counts.values())
        if expected_shares and total_exposed >= SRM_MIN_TOTAL_IDENTITIES:
            srm = srm_p_value(
                [exposure_counts.get(v, 0) for v in expected_shares],
                list(expected_shares.values()),
            )
        else:
            srm = None

        # Index events by (identifier, event_name) for fast post-exposure lookup.
        events_by_id_name: dict[tuple[str, str], list[StoredEvent]] = {}
        for ev in self.events:
            if (
                ev.environment_key == exp.environment_key
                and ev.identifier in valid
                and start_ms <= ev.timestamp_ms <= end_ms
            ):
                events_by_id_name.setdefault((ev.identifier, ev.event), []).append(ev)

        metric_results = []
        for link in exp.metrics:
            metric = self.metrics[link.metric_id]
            event_name = metric.definition["event"]
            agg = metric.aggregation
            per_variant_totals: dict[str, list[float]] = {v: [0.0, 0.0, 0.0] for v in exposure_counts}
            conv_buckets: dict[datetime, dict[str, int]] = {}

            for identifier, (variant, first_ts) in valid.items():
                post_events = [
                    ev
                    for ev in events_by_id_name.get((identifier, event_name), [])
                    if ev.timestamp_ms >= first_ts
                ]
                if agg == "occurrence":
                    unit_val = 1.0 if post_events else 0.0
                    if post_events:
                        first_conv_ts = min(ev.timestamp_ms for ev in post_events)
                        cb = _bucket_dt(first_conv_ts, granularity)
                        cmap = conv_buckets.setdefault(cb, {})
                        cmap[variant] = cmap.get(variant, 0) + 1
                elif agg == "count":
                    unit_val = float(len(post_events))
                elif agg == "sum":
                    unit_val = sum(_float_or_zero(ev.value) for ev in post_events)
                elif agg == "mean":
                    unit_val = (
                        sum(_float_or_zero(ev.value) for ev in post_events) / len(post_events)
                        if post_events
                        else 0.0
                    )
                else:
                    unit_val = 0.0

                t = per_variant_totals[variant]
                t[0] += 1.0
                t[1] += unit_val
                t[2] += unit_val * unit_val

            variant_stats = {
                v: VariantStats(n=int(t[0]), sum=t[1], sum_squares=t[2])
                for v, t in per_variant_totals.items()
            }
            inference = infer_metric_variants(
                aggregation=agg,
                direction=metric.direction,
                variants=variant_stats,
            )
            conv_ts = (
                {
                    "granularity": granularity,
                    "points": [
                        {"bucket": _iso(b), "converted_identities": conv_buckets[b]}
                        for b in sorted(conv_buckets)
                    ],
                }
                if agg == "occurrence"
                else None
            )
            metric_results.append(
                {
                    "metric_id": metric.id,
                    "variants": {
                        v: {"n": vs.n, "sum": vs.sum, "sum_squares": vs.sum_squares}
                        for v, vs in variant_stats.items()
                    },
                    "inference": inference,
                    "conversions_timeseries": conv_ts,
                }
            )

        exp.results_cache = {
            "as_of": _iso(as_of),
            "last_error_at": None,
            "refresh_requested_at": exp.results_refresh_requested_at or _iso(as_of),
            "payload": {
                "srm_p_value": srm,
                "metrics": metric_results,
                "exposures_timeseries": {
                    "granularity": granularity,
                    "points": [
                        {"bucket": _iso(b), "new_identities": exposure_buckets[b]}
                        for b in sorted(exposure_buckets)
                    ],
                },
            },
        }

    def _check_refresh_allowed(
        self,
        exp: Experiment,
        *,
        is_final: bool,
        last_refresh_iso: str | None,
        min_interval: timedelta,
        before_start_msg: str,
        final_msg: str,
    ) -> None:
        if exp.started_at is None:
            raise SandboxAPIError(400, before_start_msg)
        if is_final:
            raise SandboxAPIError(400, final_msg)
        if self.rate_limit_enabled and last_refresh_iso:
            last_dt = _parse_iso(last_refresh_iso)
            if last_dt is not None:
                remaining = (min_interval - (_utc_now() - last_dt)).total_seconds()
                if remaining > 0:
                    wait_sec = max(1, math.ceil(remaining))
                    raise SandboxAPIError(
                        429,
                        f"A refresh was requested recently. Expected available in {wait_sec} seconds.",
                        headers={"Retry-After": str(wait_sec)},
                    )

    def refresh_results(self, env_key: str, experiment_id: int) -> None:
        with self._lock:
            exp = self._get_experiment(env_key, experiment_id)
            self._check_refresh_allowed(
                exp,
                is_final=exp.is_results_final(),
                last_refresh_iso=exp.results_refresh_requested_at,
                min_interval=RESULTS_REFRESH_MIN_INTERVAL,
                before_start_msg="Cannot refresh results before the experiment starts.",
                final_msg="Results are final for this completed experiment.",
            )
            now = _utc_now()
            exp.results_refresh_requested_at = _iso(now)
            self._compute_results_locked(exp, as_of=now)
            self._save_to_disk()

    def get_results(self, env_key: str, experiment_id: int) -> dict[str, Any]:
        with self._lock:
            exp = self._get_experiment(env_key, experiment_id)
            if exp.results_cache is None:
                return {"results": None}
            return {
                "results": {
                    **exp.results_cache,
                    "is_final": exp.is_results_final(),
                }
            }

    def refresh_exposures(self, env_key: str, experiment_id: int) -> None:
        with self._lock:
            exp = self._get_experiment(env_key, experiment_id)
            self._check_refresh_allowed(
                exp,
                is_final=exp.is_exposures_final(),
                last_refresh_iso=exp.exposures_refresh_requested_at,
                min_interval=EXPOSURES_REFRESH_MIN_INTERVAL,
                before_start_msg="Cannot refresh exposures before the experiment starts.",
                final_msg="Exposures are final for this completed experiment.",
            )
            now = _utc_now()
            exp.exposures_refresh_requested_at = _iso(now)
            self._compute_exposures_locked(exp, as_of=now)
            self._save_to_disk()

    def get_exposures(self, env_key: str, experiment_id: int) -> dict[str, Any]:
        with self._lock:
            exp = self._get_experiment(env_key, experiment_id)
            if exp.exposures_cache is None:
                return {"exposures": None}
            return {
                "exposures": {
                    **exp.exposures_cache,
                    "is_final": exp.is_exposures_final(),
                }
            }

    # ------------------------------------------------------------------
    # SDK Flag & Identity Evaluation + Environment Document
    # ------------------------------------------------------------------

    def get_flags(self, env_key: str) -> list[dict[str, Any]]:
        with self._lock:
            self.resolve_env_key(env_key)
            out = []
            for feat in sorted(self.features.values(), key=lambda f: f.id):
                if feat.is_archived:
                    continue
                out.append(
                    {
                        "id": feat.id,
                        "feature": {
                            "id": feat.id,
                            "name": feat.name,
                            "type": feat.type,
                        },
                        "enabled": feat.env_enabled,
                        "feature_state_value": feat.env_value,
                    }
                )
            return out

    def evaluate_identity(
        self, env_key: str, identifier: str, traits_in: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        with self._lock:
            canonical = self.resolve_env_key(env_key)
            if not identifier:
                raise SandboxAPIError(400, {"identifier": ["This field is required."]})
            stored = self.identities.setdefault(identifier, {"traits": []})
            if traits_in:
                trait_map = {t["trait_key"]: t for t in stored["traits"] if isinstance(t, dict) and "trait_key" in t}
                for item in traits_in:
                    if isinstance(item, dict) and "trait_key" in item:
                        trait_map[item["trait_key"]] = item
                stored["traits"] = list(trait_map.values())

            flags_out = []
            for feat in sorted(self.features.values(), key=lambda f: f.id):
                if feat.is_archived:
                    continue
                flags_out.append(self._evaluate_feature_for_identity(canonical, feat, identifier))

            self._save_to_disk()
            return {
                "identifier": identifier,
                "traits": stored["traits"],
                "flags": flags_out,
            }

    def _evaluate_feature_for_identity(
        self, env_key: str, feat: Feature, identifier: str
    ) -> dict[str, Any]:
        exp = self._active_experiment_for_feature(env_key, feat.id)
        if exp is not None and exp.rollout.get("enabled", True):
            raw_rollout_pct = exp.rollout.get("rollout_percentage")
            rollout_pct = float(raw_rollout_pct) if raw_rollout_pct is not None else 100.0
            enrolled = rollout_pct >= 100.0 or (
                hashed_percentage_sha256(f"rollout:{exp.id}", identifier) < rollout_pct
            )
            if enrolled:
                bucket = hashed_percentage_sha256(feat.name, identifier)
                cumulative = 0.0
                for mv in exp.rollout.get("multivariate_feature_state_values") or []:
                    oid = int(mv["multivariate_feature_option"])
                    alloc = float(mv.get("percentage_allocation") or 0.0)
                    cumulative += alloc
                    if bucket < cumulative:
                        opt = next((o for o in feat.multivariate_options if o.id == oid), None)
                        if opt is not None:
                            return {
                                "id": feat.id,
                                "feature": {"id": feat.id, "name": feat.name, "type": feat.type},
                                "enabled": True,
                                "feature_state_value": opt.scalar_value(),
                                "variant": opt.key or str(opt.scalar_value()),
                                "reason": f"SPLIT; weight={alloc}",
                                "metadata": {
                                    "experiment": {
                                        "id": exp.id,
                                        "name": exp.name,
                                        "in_experiment": True,
                                    }
                                },
                            }
                base_val = (exp.rollout.get("feature_state_value") or {}).get("value", feat.initial_value)
                rem_weight = max(
                    0.0,
                    100.0 - sum(
                        float(mv["percentage_allocation"])
                        for mv in (exp.rollout.get("multivariate_feature_state_values") or [])
                    ),
                )
                return {
                    "id": feat.id,
                    "feature": {"id": feat.id, "name": feat.name, "type": feat.type},
                    "enabled": True,
                    "feature_state_value": base_val,
                    "variant": CONTROL_VARIANT_KEY,
                    "reason": f"SPLIT; weight={rem_weight}",
                    "metadata": {
                        "experiment": {
                            "id": exp.id,
                            "name": exp.name,
                            "in_experiment": True,
                        }
                    },
                }

        # Non-experiment evaluation (completed rollout, paused, or standard feature)
        enabled = feat.env_enabled
        value = feat.env_value
        variant: str | None = None
        reason = "DEFAULT"
        if enabled and feat.multivariate_options:
            total_alloc = sum(feat.env_allocations.get(o.id, 0.0) for o in feat.multivariate_options)
            if total_alloc > 0:
                bucket = hashed_percentage_sha256(feat.name, identifier)
                cumulative = 0.0
                for opt in feat.multivariate_options:
                    alloc = feat.env_allocations.get(opt.id, 0.0)
                    cumulative += alloc
                    if bucket < cumulative:
                        value = opt.scalar_value()
                        variant = opt.key or str(value)
                        reason = f"SPLIT; weight={alloc}"
                        break
                else:
                    variant = CONTROL_VARIANT_KEY
                    reason = f"SPLIT; weight={max(0.0, 100.0 - total_alloc)}"
            else:
                variant = CONTROL_VARIANT_KEY
                reason = "DEFAULT"

        out: dict[str, Any] = {
            "id": feat.id,
            "feature": {"id": feat.id, "name": feat.name, "type": feat.type},
            "enabled": enabled,
            "feature_state_value": value,
            "reason": reason,
            "metadata": {},
        }
        if variant is not None:
            out["variant"] = variant
        return out

    def get_environment_document(self, env_key: str) -> dict[str, Any]:
        with self._lock:
            env = self.get_environment(env_key)
            proj = self._get_project(env["project"])
            feature_states = []
            for feat in sorted(self.features.values(), key=lambda f: f.id):
                if feat.is_archived:
                    continue
                feature_states.append(
                    {
                        "django_id": feat.id,
                        "feature": {"id": feat.id, "name": feat.name, "type": feat.type},
                        "enabled": feat.env_enabled,
                        "feature_state_value": feat.env_value,
                        "multivariate_feature_state_values": [
                            {
                                "id": o.id,
                                "multivariate_feature_option": o.to_dict(),
                                "percentage_allocation": feat.env_allocations.get(o.id, 0.0),
                            }
                            for o in feat.multivariate_options
                        ],
                    }
                )
            return {
                "api_key": env["api_key"],
                "project": proj,
                "feature_states": feature_states,
                "segments": [],
            }

    # ------------------------------------------------------------------
    # SDK Event Ingestion
    # ------------------------------------------------------------------

    def ingest_events(self, env_key: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            canonical = self.resolve_env_key(env_key)
            raw_events = body.get("events")
            if not isinstance(raw_events, list) or len(raw_events) == 0:
                return 400, {"accepted": 0, "rejected": [], "error": "events must be non-empty"}

            now = _utc_now()
            min_age_ms = int((now - timedelta(days=MAX_EVENT_AGE_DAYS)).timestamp() * 1000)
            max_future_ms = int((now + timedelta(hours=MAX_FUTURE_SKEW_HOURS)).timestamp() * 1000)
            collected_iso = _iso(now) or ""

            accepted: list[StoredEvent] = []
            rejected: list[dict[str, Any]] = []

            for idx, item in enumerate(raw_events):
                err = self._validate_event(item, min_age_ms=min_age_ms, max_future_ms=max_future_ms)
                if err:
                    rejected.append({"index": idx, "error": err})
                    continue
                accepted.append(
                    StoredEvent(
                        environment_key=canonical,
                        event=item["event"],
                        feature_name=item.get("feature_name"),
                        identifier=item.get("identifier") or "",
                        value=item.get("value"),
                        traits=item.get("traits"),
                        metadata=item.get("metadata"),
                        timestamp_ms=int(item["timestamp"]),
                        collected_at=collected_iso,
                    )
                )

            self.events.extend(accepted)
            if accepted:
                self._save_to_disk()
            status_code = 202 if accepted else 400
            return status_code, {"accepted": len(accepted), "rejected": rejected}

    def _validate_event(self, item: Any, *, min_age_ms: int, max_future_ms: int) -> str | None:
        if not isinstance(item, dict):
            return "event payload must be an object"
        name = item.get("event")
        if not isinstance(name, str) or not name.strip():
            return "event: This field may not be blank."
        if len(name) > MAX_EVENT_NAME_CHARS:
            return f"event: Must be at most {MAX_EVENT_NAME_CHARS} characters."
        if name.startswith("$") and name != EXPOSURE_EVENT_NAME:
            return "event: The `$` prefix is reserved."
        if name == EXPOSURE_EVENT_NAME and not item.get("feature_name"):
            return f"feature_name: Required for {EXPOSURE_EVENT_NAME} events."

        ts = item.get("timestamp")
        if isinstance(ts, bool) or not isinstance(ts, int):
            return "timestamp: A valid integer is required."
        if ts <= MIN_TIMESTAMP_MS:
            return "timestamp: Timestamp must be after 2020-01-01."
        if ts > max_future_ms:
            return "timestamp: Timestamp is too far in the future."
        if ts < min_age_ms:
            return f"timestamp: Timestamp is older than {MAX_EVENT_AGE_DAYS} days."

        for field_name, limit in (
            ("value", MAX_VALUE_BYTES),
            ("traits", MAX_TRAITS_BYTES),
            ("metadata", MAX_METADATA_BYTES),
        ):
            val = item.get(field_name)
            if val is not None:
                try:
                    encoded = json.dumps(val, ensure_ascii=False, allow_nan=False).encode("utf-8")
                except (TypeError, ValueError):
                    return f"{field_name}: Invalid JSON value."
                if len(encoded) > limit:
                    return f"{field_name}: Must serialise to at most {limit} bytes."
        return None

    # ------------------------------------------------------------------
    # Sandbox Reset & Scenario Seeding
    # ------------------------------------------------------------------

    def reset(self, *, preseed: bool | None = None) -> dict[str, Any]:
        with self._lock:
            should_preseed = self.default_preseed if preseed is None else preseed
            self._init_empty(preseed=should_preseed)
            self._save_to_disk()
            return {"status": "reset", "preseeded": should_preseed}

    def _preseed_default_experiment(self) -> int:
        feat = self.create_feature(
            1,
            {
                "name": "workspace_onboarding_mode",
                "description": "Controls workspace onboarding mode",
                "initial_value": "blank_canvas",
                "default_enabled": True,
            },
        )
        mv = self.create_mv_option(
            1,
            feat["id"],
            {
                "type": "unicode",
                "string_value": "preloaded_starter",
                "default_percentage_allocation": 0.0,
                "key": "preloaded_starter",
            },
        )
        m1 = self.create_metric(
            DEFAULT_CLIENT_KEY,
            {
                "name": "First Run Completed",
                "description": "Visitor executes their first valid spec run in Workspace Sandbox",
                "aggregation": "occurrence",
                "direction": "up",
                "definition": {"version": 1, "event": "first_run_completed"},
            },
        )
        m2 = self.create_metric(
            DEFAULT_CLIENT_KEY,
            {
                "name": "Session Reset or Error",
                "description": "Guardrail tracking workspace resets or validation/runtime errors",
                "aggregation": "occurrence",
                "direction": "down",
                "definition": {"version": 1, "event": "session_reset_or_error"},
            },
        )
        exp = self.create_experiment(
            DEFAULT_CLIENT_KEY,
            {
                "feature": feat["id"],
                "name": "Workspace Onboarding Mode Test",
                "hypothesis": "Preloaded starter spec increases first_run_completed without raising session_reset_or_error",
                "metrics": [
                    {"metric": m1["id"], "expected_direction": "increase"},
                    {"metric": m2["id"], "expected_direction": "not_increase"},
                ],
                "experiment_rollout": {
                    "enabled": True,
                    "rollout_percentage": 100,
                    "feature_state_value": {"type": "string", "value": "blank_canvas"},
                    "multivariate_feature_state_values": [
                        {"multivariate_feature_option": mv["id"], "percentage_allocation": 50}
                    ],
                },
            },
        )
        self.start_experiment(DEFAULT_CLIENT_KEY, exp["id"])
        return exp["id"]

    def seed_scenario(self, scenario: str) -> dict[str, Any]:
        scenarios: dict[str, tuple[int, int, int, int, int, int]] = {
            # (ctrl_n, trt_n, ctrl_conv, trt_conv, ctrl_guard, trt_guard)
            "collecting": (30, 30, 10, 14, 2, 2),
            "aa": (400, 400, 120, 121, 32, 32),
            "mirage": (259, 243, 81, 85, 23, 13),
            "guardrail": (400, 400, 120, 184, 32, 88),
            "converged": (400, 400, 120, 184, 32, 30),
            "srm": (350, 150, 105, 70, 28, 12),
        }
        if scenario not in scenarios:
            raise SandboxAPIError(
                400,
                f"Unknown scenario {scenario!r}. Choose from: {', '.join(sorted(scenarios))}.",
            )
        ctrl_n, trt_n, ctrl_conv, trt_conv, ctrl_guard, trt_guard = scenarios[scenario]

        with self._lock:
            self._init_empty(preseed=True)
            exp = self.experiments[1]
            # Anchor experiment start 15 minutes ago so events land cleanly in window.
            base_dt = _utc_now() - timedelta(minutes=15)
            exp.started_at = _iso(base_dt)
            base_ms = int(base_dt.timestamp() * 1000) + 1000
            collected_iso = _iso(_utc_now()) or ""

            def emit_arm(prefix: str, variant: str, total: int, convs: int, guards: int) -> None:
                for i in range(total):
                    uid = f"seed_{scenario}_{prefix}_{i}"
                    exp_ts = base_ms + i * 100
                    self.events.append(
                        StoredEvent(
                            environment_key=DEFAULT_CLIENT_KEY,
                            event=EXPOSURE_EVENT_NAME,
                            feature_name="workspace_onboarding_mode",
                            identifier=uid,
                            value=variant,
                            traits=None,
                            metadata={"experiment_id": exp.id},
                            timestamp_ms=exp_ts,
                            collected_at=collected_iso,
                        )
                    )
                    if i < convs:
                        self.events.append(
                            StoredEvent(
                                environment_key=DEFAULT_CLIENT_KEY,
                                event="first_run_completed",
                                feature_name=None,
                                identifier=uid,
                                value="1",
                                traits=None,
                                metadata=None,
                                timestamp_ms=exp_ts + 50,
                                collected_at=collected_iso,
                            )
                        )
                    if i < guards:
                        self.events.append(
                            StoredEvent(
                                environment_key=DEFAULT_CLIENT_KEY,
                                event="session_reset_or_error",
                                feature_name=None,
                                identifier=uid,
                                value="1",
                                traits=None,
                                metadata=None,
                                timestamp_ms=exp_ts + 75,
                                collected_at=collected_iso,
                            )
                        )

            emit_arm("ctrl", "control", ctrl_n, ctrl_conv, ctrl_guard)
            emit_arm("trt", "preloaded_starter", trt_n, trt_conv, trt_guard)

            now = _utc_now()
            self._compute_results_locked(exp, as_of=now)
            self._compute_exposures_locked(exp, as_of=now)
            # Keep refresh timestamps unset so subsequent manual refresh tests aren't throttled.
            exp.results_refresh_requested_at = None
            exp.exposures_refresh_requested_at = None
            self._save_to_disk()
            return {
                "scenario": scenario,
                "experiment_id": exp.id,
                "feature_id": exp.feature_id,
                "results": self.get_results(DEFAULT_CLIENT_KEY, exp.id)["results"],
            }


def _float_or_zero(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        v = float(value)
        return v if math.isfinite(v) else 0.0
    except (TypeError, ValueError):
        return 0.0
