"""Bayesian statistics and deterministic bucketing for the Local Flagsmith Sandbox.

Matches Flagsmith's `api/experimentation/stats.py`, `constants.py`, and
`services.py` (`compare_to_control`, `srm_p_value`, threshold floors, and
lower-is-better chance_to_win inversion), plus deterministic SHA-256
percentage bucketing for local identity evaluation.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from statistics import NormalDist
from typing import Any

_STANDARD_NORMAL = NormalDist()
_Z_95 = 1.959963984540054

EXPOSURE_EVENT_NAME = "$flag_exposure"
CONTROL_VARIANT_KEY = "control"

EXPOSURE_HOURLY_BUCKET_MAX_WINDOW = timedelta(hours=72)
EXPOSURES_REFRESH_MIN_INTERVAL = timedelta(minutes=5)
RESULTS_REFRESH_MIN_INTERVAL = timedelta(minutes=5)

RESULTS_MIN_IDENTITIES_PER_VARIANT = 50
RESULTS_MIN_CONVERSIONS_PER_VARIANT = 5
SRM_MIN_TOTAL_IDENTITIES = 100

MIN_TIMESTAMP_MS = 1_577_836_800_000
MAX_FUTURE_SKEW_HOURS = 24
MAX_EVENT_AGE_DAYS = 10
MAX_EVENT_NAME_CHARS = 256
MAX_BODY_BYTES = 2_097_152
MAX_VALUE_BYTES = 128 * 1024
MAX_TRAITS_BYTES = 32 * 1024
MAX_METADATA_BYTES = 8 * 1024


@dataclass(frozen=True)
class VariantStats:
    """Running totals for one experiment variant."""

    n: int
    sum: float
    sum_squares: float

    @property
    def mean(self) -> float:
        return self.sum / self.n

    @property
    def variance(self) -> float:
        if self.n < 2:
            return 0.0
        return max(0.0, (self.sum_squares - self.sum**2 / self.n) / (self.n - 1))


@dataclass(frozen=True)
class Inference:
    """Bayesian delta-method inference comparing treatment to control."""

    lift: float
    ci_low: float
    ci_high: float
    chance_to_win: float


def compare_to_control(
    control: VariantStats,
    treatment: VariantStats,
) -> Inference | None:
    """Compute relative lift, 95% credible interval, and win probability."""
    if control.n < 2 or treatment.n < 2 or control.mean <= 0:
        return None

    lift = (treatment.mean - control.mean) / control.mean
    variance = treatment.variance / (
        treatment.n * control.mean**2
    ) + treatment.mean**2 * control.variance / (control.n * control.mean**4)
    standard_error = math.sqrt(variance)
    if standard_error == 0:
        certainty = 0.5 if lift == 0 else float(lift > 0)
        return Inference(lift=lift, ci_low=lift, ci_high=lift, chance_to_win=certainty)

    return Inference(
        lift=lift,
        ci_low=lift - _Z_95 * standard_error,
        ci_high=lift + _Z_95 * standard_error,
        chance_to_win=_STANDARD_NORMAL.cdf(lift / standard_error),
    )


def srm_p_value(
    observed: Sequence[int],
    expected_shares: Sequence[float],
) -> float | None:
    """Chi-squared goodness-of-fit p-value for Sample Ratio Mismatch."""
    total = sum(observed)
    if len(observed) < 2 or total == 0 or any(s <= 0 for s in expected_shares):
        return None

    statistic = sum(
        (count - total * share) ** 2 / (total * share)
        for count, share in zip(observed, expected_shares, strict=True)
    )
    return _chi_squared_survival(statistic, degrees_of_freedom=len(observed) - 1)


def _chi_squared_survival(statistic: float, degrees_of_freedom: int) -> float:
    """Exact chi-squared survival function for integer degrees of freedom."""
    if statistic <= 0:
        return 1.0
    y = statistic / 2.0
    if degrees_of_freedom % 2:
        a = 0.5
        survival = math.erfc(math.sqrt(y))
    else:
        a = 1.0
        survival = math.exp(-y)
    while a + 1.0 <= degrees_of_freedom / 2.0:
        survival += math.exp(a * math.log(y) - y - math.lgamma(a + 1.0))
        a += 1.0
    return survival


def infer_treatment(
    *,
    aggregation: str,
    direction: str,
    control: VariantStats | None,
    treatment: VariantStats,
) -> Inference | None:
    """Apply Flagsmith minimum data floors and direction-aware inference."""
    if (
        control is None
        or control.n < RESULTS_MIN_IDENTITIES_PER_VARIANT
        or treatment.n < RESULTS_MIN_IDENTITIES_PER_VARIANT
    ):
        return None
    if aggregation == "occurrence" and (
        control.sum < RESULTS_MIN_CONVERSIONS_PER_VARIANT
        or treatment.sum < RESULTS_MIN_CONVERSIONS_PER_VARIANT
    ):
        return None
    inference = compare_to_control(control, treatment)
    if inference is not None and direction == "down":
        inference = replace(inference, chance_to_win=1.0 - inference.chance_to_win)
    return inference


def infer_metric_variants(
    *,
    aggregation: str,
    direction: str,
    variants: dict[str, VariantStats],
) -> dict[str, dict[str, float] | None]:
    """Build Flagsmith `inference` map for every non-control variant."""
    control = variants.get(CONTROL_VARIANT_KEY)
    out: dict[str, dict[str, float] | None] = {}
    for variant_key, treatment in variants.items():
        if variant_key == CONTROL_VARIANT_KEY:
            continue
        inf = infer_treatment(
            aggregation=aggregation,
            direction=direction,
            control=control,
            treatment=treatment,
        )
        out[variant_key] = asdict(inf) if inf is not None else None
    return out


def hashed_percentage_sha256(feature_id_or_name: str | int, identifier: str) -> float:
    """Deterministic SHA-256 percentage in [0.0, 100.0) for (feature, identifier)."""
    payload = f"{feature_id_or_name}:{identifier}".encode("utf-8")
    digest = hashlib.sha256(payload).digest()
    numerator = int.from_bytes(digest[:8], "big")
    value = (numerator / (1 << 64)) * 100.0
    return 0.0 if value >= 100.0 else value


def _serialize_stats_map(variants: dict[str, VariantStats]) -> dict[str, dict[str, Any]]:
    return {k: asdict(v) for k, v in variants.items()}
