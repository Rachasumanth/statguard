"""Bayesian statistics and deterministic bucketing for the Local Flagsmith Sandbox.

Matches Flagsmith's `api/experimentation/stats.py`, `constants.py`, and
`services.py` (`compare_to_control`, `srm_p_value`, threshold floors, and
lower-is-better chance_to_win inversion), plus deterministic SHA-256
percentage bucketing for local identity evaluation. Both `agent/statguard_agent/stats.py`
and `sandbox/stats.py` enforce identical unbiased `(n-1)` variance and NaN/Inf guards.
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
        # Guard n <= 0 and non-finite totals so unexposed/empty arms return 0.0 instead of ZeroDivisionError.
        if self.n <= 0 or not math.isfinite(self.sum):
            return 0.0
        return self.sum / self.n

    @property
    def variance(self) -> float:
        if self.n < 2 or not math.isfinite(self.sum) or not math.isfinite(self.sum_squares):
            return 0.0
        return max(0.0, (self.sum_squares - self.sum**2 / self.n) / (self.n - 1))


@dataclass(frozen=True)
class Inference:
    """Bayesian delta-method inference comparing treatment to control."""

    lift: float
    ci_low: float
    ci_high: float
    chance_to_win: float

    @property
    def crosses_zero(self) -> bool:
        return self.ci_low <= 0.0 <= self.ci_high


def compare_to_control(
    control: VariantStats,
    treatment: VariantStats,
) -> Inference | None:
    """Compute relative lift, 95% credible interval, and win probability."""
    if (
        control.n < 2
        or treatment.n < 2
        or not math.isfinite(control.sum)
        or not math.isfinite(treatment.sum)
        or not math.isfinite(control.sum_squares)
        or not math.isfinite(treatment.sum_squares)
        or control.mean <= 0
    ):
        return None

    lift = (treatment.mean - control.mean) / control.mean
    variance = treatment.variance / (
        treatment.n * control.mean**2
    ) + treatment.mean**2 * control.variance / (control.n * control.mean**4)
    if not math.isfinite(lift) or not math.isfinite(variance):
        return None
    standard_error = math.sqrt(max(0.0, variance))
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
    if (
        len(observed) < 2
        or len(observed) != len(expected_shares)
        or any(c < 0 for c in observed)
        or any(not math.isfinite(s) or s <= 0 for s in expected_shares)
    ):
        return None
    total = sum(observed)
    if total == 0:
        return None

    share_sum = float(sum(expected_shares))
    if not math.isfinite(share_sum) or share_sum <= 0.0:
        return None
    norm_shares = [float(s) / share_sum for s in expected_shares] if abs(share_sum - 1.0) > 1e-6 else expected_shares

    statistic = sum(
        (count - total * share) ** 2 / (total * share)
        for count, share in zip(observed, norm_shares, strict=True)
    )
    return _chi_squared_survival(statistic, degrees_of_freedom=len(observed) - 1)


def wilson_hilferty_p_value(statistic: float, degrees_of_freedom: int) -> float:
    """Wilson-Hilferty cube-root normal approximation for chi-squared survival p-value."""
    if degrees_of_freedom <= 0 or math.isnan(statistic) or statistic <= 0.0:
        return 1.0
    if math.isinf(statistic):
        return 0.0
    k = float(degrees_of_freedom)
    term = 2.0 / (9.0 * k)
    z = ((statistic / k) ** (1.0 / 3.0) - (1.0 - term)) / math.sqrt(term)
    return max(0.0, min(1.0, 1.0 - _STANDARD_NORMAL.cdf(z)))


def _chi_squared_survival(statistic: float, degrees_of_freedom: int) -> float:
    """Exact chi-squared survival function for integer degrees of freedom."""
    if degrees_of_freedom <= 0 or math.isnan(statistic) or statistic <= 0:
        return 1.0
    if math.isinf(statistic):
        return 0.0
    if degrees_of_freedom == 1:
        return math.erfc(math.sqrt(statistic / 2.0))
    if degrees_of_freedom > 100:
        return wilson_hilferty_p_value(statistic, degrees_of_freedom)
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
    return max(0.0, min(1.0, survival))


def estimate_additional_sessions_per_arm(
    *,
    control_n: int,
    control_rate: float,
    variant_n: int,
    variant_rate: float,
    lift: float | None,
    ci_low: float | None,
    ci_high: float | None,
    chance_to_win: float | None,
    min_chance_to_win: float = 0.95,
) -> int | None:
    """Estimate additional sessions per arm using 1/(n-1) sample variance."""
    if (
        lift is None
        or control_n < 2
        or variant_n < 2
        or not math.isfinite(lift)
        or not math.isfinite(control_rate)
        or not math.isfinite(variant_rate)
        or not math.isfinite(min_chance_to_win)
        or min_chance_to_win <= 0.0
        or min_chance_to_win >= 1.0
    ):
        return None
    if ci_low is not None and not math.isfinite(ci_low):
        return None
    if ci_high is not None and not math.isfinite(ci_high):
        return None
    if chance_to_win is not None and not math.isfinite(chance_to_win):
        return None
    if ci_low is not None and ci_low > 0 and chance_to_win is not None and chance_to_win >= min_chance_to_win:
        return 0
    if lift <= 0:
        return None

    se_obs: float | None = None
    if ci_low is not None and ci_high is not None and ci_high > ci_low:
        se_obs = (ci_high - ci_low) / (2.0 * _Z_95)
    elif control_rate > 0:
        ratio = variant_rate / control_rate
        var_t = variant_rate * max(0.0, 1.0 - variant_rate) / (variant_n - 1)
        var_c = (ratio ** 2) * control_rate * max(0.0, 1.0 - control_rate) / (control_n - 1)
        se_obs = math.sqrt(max(0.0, (var_t + var_c) / (control_rate ** 2)))

    if se_obs is None or not math.isfinite(se_obs) or se_obs <= 0:
        return None

    z_required = max(_Z_95, _STANDARD_NORMAL.inv_cdf(min_chance_to_win))
    se_target = lift / z_required
    if se_target <= 0 or se_obs <= se_target:
        return 0

    scale = (se_obs / se_target) ** 2
    if not math.isfinite(scale):
        return None
    current_per_arm = (control_n + variant_n) / 2.0
    raw_additional = current_per_arm * (scale - 1.0)
    if not math.isfinite(raw_additional):
        return None
    return max(1, int(math.ceil(raw_additional)))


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
    if aggregation.strip().lower() == "occurrence" and (
        control.sum < RESULTS_MIN_CONVERSIONS_PER_VARIANT
        or treatment.sum < RESULTS_MIN_CONVERSIONS_PER_VARIANT
    ):
        return None
    inference = compare_to_control(control, treatment)
    if inference is not None and direction.strip().lower() in ("down", "not_increase", "decrease"):
        # Lower-is-better guardrails invert chance_to_win to P(treatment < control).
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
