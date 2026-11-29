"""Canonical statistical math engine for StatGuard.

Single source of truth for:
- Sample variance using unbiased denominator (n - 1) instead of population n
- Welch / delta-method Bayesian/Normal win probability & 95% credible interval
  (ci_low, ci_high, crosses_zero) to catch "Bayesian Mirage" false positives
- Chi-squared SRM p-value (exact integer-df survival + Wilson-Hilferty approximation)
  to catch broken SDK bucketing or instrumentation leaks before trusting lift
- Additional sessions per arm estimator (1/sqrt(n) standard-error scaling)
- Local OSS fallback inference when Flagsmith `/results/` returns `inference: null`
  (Flagsmith OSS omits warehouse-computed Bayesian stats while still returning raw n/sum)
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any

_STD_NORM = NormalDist()
Z_95 = 1.959963984540054  # NormalDist().inv_cdf(0.975)

CONTROL_VARIANT_KEY = "control"
# Flagsmith warehouse floors: inference stays suppressed until both arms reach 50 identities & 5 conversions.
RESULTS_MIN_IDENTITIES_PER_VARIANT = 50
RESULTS_MIN_CONVERSIONS_PER_VARIANT = 5
SRM_MIN_TOTAL_IDENTITIES = 100
DEFAULT_MIN_CHANCE_TO_WIN = 0.95
DEFAULT_SRM_ALPHA = 0.001

INFERENCE_SOURCE_WAREHOUSE = "flagsmith_warehouse"
INFERENCE_SOURCE_OSS_FALLBACK = "local_oss_fallback"
INFERENCE_SOURCE_UNAVAILABLE = "unavailable"


def _is_up_direction(direction: str) -> bool:
    return direction.strip().lower() not in ("down", "not_increase", "decrease")


@dataclass(frozen=True)
class VariantStats:
    """Running summary totals for one experiment variant."""

    n: int
    sum: float
    sum_squares: float | None = None

    @property
    def mean(self) -> float:
        if self.n <= 0 or not math.isfinite(self.sum):
            return 0.0
        return self.sum / self.n

    def effective_sum_squares(self, aggregation: str = "occurrence") -> float | None:
        """Return explicit sum_squares, or binary identity sum_squares == sum for occurrence."""
        if self.sum_squares is not None:
            ss = float(self.sum_squares)
            return ss if math.isfinite(ss) else None
        # For binary occurrence metrics (0/1 per identity), x_i^2 == x_i, so sum_squares == sum
        # even when OSS Flagsmith `/results/` omits `sum_squares`.
        if (
            aggregation.strip().lower() == "occurrence"
            and math.isfinite(self.sum)
            and 0.0 <= self.sum <= float(self.n)
        ):
            return float(self.sum)
        return None

    def sample_variance(self, aggregation: str = "occurrence") -> float | None:
        """Unbiased sample variance with denominator (n - 1)."""
        if self.n < 2:
            return 0.0
        if not math.isfinite(self.sum):
            return None
        ss = self.effective_sum_squares(aggregation)
        if ss is None:
            return None
        return max(0.0, (ss - (self.sum ** 2) / self.n) / (self.n - 1))

    @property
    def variance(self) -> float:
        """Unbiased sample variance assuming occurrence fallback when sum_squares is absent."""
        var = self.sample_variance("occurrence")
        return 0.0 if var is None else var


@dataclass(frozen=True)
class BayesianInference:
    """Welch / delta-method Bayesian relative lift, 95% credible interval, and win probability."""

    lift: float
    ci_low: float
    ci_high: float
    chance_to_win: float
    crosses_zero: bool
    standard_error: float
    inference_source: str = INFERENCE_SOURCE_OSS_FALLBACK

    def to_dict(self) -> dict[str, Any]:
        return {
            "lift": self.lift,
            "ci_low": self.ci_low,
            "ci_high": self.ci_high,
            "chance_to_win": self.chance_to_win,
            "crosses_zero": self.crosses_zero,
            "inference_source": self.inference_source,
        }


def compare_to_control(
    control: VariantStats,
    treatment: VariantStats,
    *,
    aggregation: str = "occurrence",
    direction: str = "up",
    inference_source: str = INFERENCE_SOURCE_OSS_FALLBACK,
) -> BayesianInference | None:
    """Compute relative lift, 95% credible interval, crosses_zero, and win probability."""
    # Guard n < 2 (unbiased n-1 denominator), non-finite inputs, and zero/negative baseline mean.
    if (
        control.n < 2
        or treatment.n < 2
        or not math.isfinite(control.sum)
        or not math.isfinite(treatment.sum)
        or control.mean <= 0.0
        or not math.isfinite(control.mean)
        or not math.isfinite(treatment.mean)
    ):
        return None

    control_var = control.sample_variance(aggregation)
    treatment_var = treatment.sample_variance(aggregation)
    if (
        control_var is None
        or treatment_var is None
        or not math.isfinite(control_var)
        or not math.isfinite(treatment_var)
    ):
        return None

    lift = (treatment.mean - control.mean) / control.mean
    # Delta-method variance of (T/C - 1) assuming independent arms.
    variance = treatment_var / (treatment.n * (control.mean ** 2)) + (
        (treatment.mean ** 2) * control_var / (control.n * (control.mean ** 4))
    )
    if not math.isfinite(lift) or not math.isfinite(variance):
        return None

    standard_error = math.sqrt(max(0.0, variance))
    if standard_error == 0.0:
        # Degenerate zero-variance arm (e.g. equal 100% rates or 0% treatment vs >0% control).
        p_pos = 0.5 if lift == 0.0 else float(lift > 0.0)
        chance_to_win = p_pos if _is_up_direction(direction) else (1.0 - p_pos)
        return BayesianInference(
            lift=lift,
            ci_low=lift,
            ci_high=lift,
            chance_to_win=chance_to_win,
            crosses_zero=(lift == 0.0),
            standard_error=0.0,
            inference_source=inference_source,
        )

    ci_low = lift - Z_95 * standard_error
    ci_high = lift + Z_95 * standard_error
    p_pos = _STD_NORM.cdf(lift / standard_error)
    # Invert win probability for lower-is-better guardrails (e.g. session_reset_or_error).
    chance_to_win = p_pos if _is_up_direction(direction) else (1.0 - p_pos)
    return BayesianInference(
        lift=lift,
        ci_low=ci_low,
        ci_high=ci_high,
        chance_to_win=chance_to_win,
        # Bayesian Mirage check: high chance_to_win (~80%) can still have ci_low <= 0 <= ci_high.
        crosses_zero=(ci_low <= 0.0 <= ci_high),
        standard_error=standard_error,
        inference_source=inference_source,
    )


def infer_treatment(
    *,
    aggregation: str,
    direction: str,
    control: VariantStats | None,
    treatment: VariantStats,
    min_identities: int = RESULTS_MIN_IDENTITIES_PER_VARIANT,
    min_conversions: int = RESULTS_MIN_CONVERSIONS_PER_VARIANT,
    inference_source: str = INFERENCE_SOURCE_OSS_FALLBACK,
) -> BayesianInference | None:
    """Apply minimum data floors and compute direction-aware local inference."""
    if control is None or control.n < min_identities or treatment.n < min_identities:
        return None
    if not math.isfinite(control.sum) or not math.isfinite(treatment.sum):
        return None
    if aggregation.strip().lower() == "occurrence" and (
        control.sum < min_conversions or treatment.sum < min_conversions
    ):
        return None
    return compare_to_control(
        control,
        treatment,
        aggregation=aggregation,
        direction=direction,
        inference_source=inference_source,
    )


def wilson_hilferty_p_value(statistic: float, degrees_of_freedom: int) -> float:
    """Wilson-Hilferty cube-root normal approximation for chi-squared survival p-value."""
    if degrees_of_freedom <= 0 or math.isnan(statistic) or statistic <= 0.0:
        return 1.0
    if math.isinf(statistic):
        return 0.0
    k = float(degrees_of_freedom)
    term = 2.0 / (9.0 * k)
    z = ((statistic / k) ** (1.0 / 3.0) - (1.0 - term)) / math.sqrt(term)
    return max(0.0, min(1.0, 1.0 - _STD_NORM.cdf(z)))


def chi_squared_survival(statistic: float, degrees_of_freedom: int) -> float:
    """Exact chi-squared survival for integer df (exact erfc for df=1, series <=100, WH >100)."""
    if degrees_of_freedom <= 0 or math.isnan(statistic) or statistic <= 0.0:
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


def srm_p_value(
    observed: Sequence[int],
    expected_shares: Sequence[float],
    *,
    min_total_identities: int | None = None,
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
    if min_total_identities is not None and total < min_total_identities:
        return None

    share_sum = float(sum(expected_shares))
    if not math.isfinite(share_sum) or share_sum <= 0.0:
        return None
    norm_shares = [float(s) / share_sum for s in expected_shares] if abs(share_sum - 1.0) > 1e-6 else expected_shares

    statistic = sum(
        (count - total * share) ** 2 / (total * share)
        for count, share in zip(observed, norm_shares, strict=True)
    )
    return chi_squared_survival(statistic, degrees_of_freedom=len(observed) - 1)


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
    min_chance_to_win: float = DEFAULT_MIN_CHANCE_TO_WIN,
) -> int | None:
    """Estimate additional sessions per arm needed for the 95% CI lower bound to clear zero.

    Uses the observed delta-method standard error (recovered from the 95% credible
    interval width, or computed with unbiased 1/(n-1) variance when needed) scaled as
    1/sqrt(n). Returns 0 if the gate already clears, and None if lift <= 0 or
    insufficient/non-finite data.
    """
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
        se_obs = (ci_high - ci_low) / (2.0 * Z_95)
    elif control_rate > 0:
        ratio = variant_rate / control_rate
        var_t = variant_rate * max(0.0, 1.0 - variant_rate) / (variant_n - 1)
        var_c = (ratio ** 2) * control_rate * max(0.0, 1.0 - control_rate) / (control_n - 1)
        se_obs = math.sqrt(max(0.0, (var_t + var_c) / (control_rate ** 2)))

    if se_obs is None or not math.isfinite(se_obs) or se_obs <= 0:
        return None

    z_required = max(Z_95, _STD_NORM.inv_cdf(min_chance_to_win))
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
