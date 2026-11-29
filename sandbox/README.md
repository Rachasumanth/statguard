# Flagsmith Sandbox (`sandbox/`)

This directory is strictly an offline deterministic test double for CI unit/contract testing. All hackathon experiment proofs and demos execute against real Flagsmith Cloud.

## Why This Test Double Exists

Live Flagsmith Cloud experiments (such as `workspace_onboarding_mode`, project `56960`, experiment `1712`) should never be polluted with synthetic failure regimes, Sample Ratio Mismatch (SRM) faults, guardrail regressions, or destructive flag-archival runs during automated CI checks.

`sandbox/` solves this by providing an isolated, zero-dependency HTTP and statistical test double (`127.0.0.1:8000`) so unit, contract, and edge-case tests can deterministically exercise:

- **Statistical Edge Cases**:
  - **A/A Baseline (`aa`)**: ~50/50 split with null lift and `BLOCKED_INCONCLUSIVE`.
  - **Bayesian Mirage (`mirage`)**: ~80–84% win probability whose 95% credible interval crosses zero (`BLOCKED_INCONCLUSIVE`, exit `2`).
  - **Guardrail Regression (`guardrail`)**: Positive primary lift paired with significant `session_reset_or_error` regression (`BLOCKED_GUARDRAIL`, exit `2`).
  - **SRM & Rate-Limit Parity**: Chi-squared SRM checks (`p < 0.001`) and `429 Retry-After` refresh throttling.
  - **Converged Rollout + Dead-Code Cleanup (`converged`)**: Full `APPROVE` gate, archival, and `janitor.py` branch removal in isolated worktrees.
- **Flagsmith Parity Modules**:
  - `sandbox/stats.py`: Mirrors Flagsmith's `compare_to_control`, `srm_p_value`, threshold floors (`n >= 50`, `conversions >= 5`, `SRM total >= 100`), lower-is-better `chance_to_win` inversion, and SHA-256 percentage bucketing.
  - `sandbox/store.py`: In-memory feature/experiment/warehouse state with `$flag_exposure` deduplication, multi-variant exposure quarantine, and refresh cooldowns.
  - `sandbox/server.py`: Local HTTP server (`statguard-sandbox`) implementing SDK (`/api/v1/identities/`, `/api/v1/events`) and Management API routes with static non-secret test-double tokens (`fs_sandbox_client_key`, `fs_sandbox_admin_token`).

## Verification

Contract and parity assertions against `sandbox/` are enforced by `tests/test_contracts.py` (`test_sandbox_bayesian_stats_parity`, `test_sandbox_deterministic_bucketing_dedup_and_quarantine`, and `test_sandbox_refresh_rate_limit_429`).
