# StatGuard Statistical Decision & Janitor Rules (On-Demand Reference)

## 1. Flagsmith Stats Engine Parity Constants

- `RESULTS_MIN_IDENTITIES_PER_VARIANT = 50`
- `RESULTS_MIN_CONVERSIONS_PER_VARIANT = 5` (occurrence metrics)
- `SRM_MIN_TOTAL_IDENTITIES = 100`
- `SRM_ALPHA = 0.001` (`srm_p_value < 0.001` indicates broken randomization)
- `_Z_95 = 1.959963984540054` (Delta-method 95% credible interval on relative lift)
  - `lift = (treatment_mean - control_mean) / control_mean`
  - `chance_to_win = NormalDist().cdf(lift / se)` (`1 - cdf` when `direction == "down"`)

## 2. Gates 1–4 (`statguard evaluate`)

| Gate | Condition | Verdict | Exit Code |
| :--- | :--- | :--- | :--- |
| Gate 1: SRM | `srm_p_value != null && srm_p_value < 0.001` | `BLOCKED_SRM` | `2` |
| Gate 2: Data Floor | `inference == null` OR `n < 50` OR (`occurrence` and `sum < 5`) on control/variant | `BLOCKED_COLLECTING_DATA` | `2` |
| Gate 3: Primary Goal (`increase`) | `ci_low <= 0` OR `chance_to_win < 0.95` | `BLOCKED_INCONCLUSIVE` | `2` |
| Gate 4: Guardrail (`not_increase`) | `ci_low > 0` OR `chance_to_win < 0.05` (credible regression) | `BLOCKED_GUARDRAIL` | `2` |
| All Pass | Gates 1–4 satisfied across all attached metrics | `SHIP_READY` | `0` |

### Bayesian Mirage Example
With `control: 75/247 (30.4%)` and `preloaded_starter: 89/255 (34.9%)`:
- `lift = +14.9%`, `chance_to_win = ~84%` (looks tempting in naive dashboards)
- `95% CI = [-14.1%, +44.0%]` crosses `0` -> Gate 3 **BLOCKS** (`BLOCKED_INCONCLUSIVE`) and computes `additional_sessions_needed_per_arm` from observed SE: `n_req = ceil(n * (Z_95 * se / lift)^2)`.

## 3. Gates 5–6 (`statguard ship`)

- **Gate 5 (Human Approval)**: Prints statistical scorecard and dead-code removal preview, then prompts `Type APPROVE to ship winner and clean up flag: `. Any input other than exact `APPROVE` (or EOF) aborts with exit code `3` and zero mutations.
- **Gate 6 (Complete + Archive + Dead-Code Janitor + PR)**:
  1. `POST .../experiments/{id}/complete/` (`rollout_decision`: `"variant"` or `"control"`).
  2. Archive feature (`flagsmith feature update <flag> --archive` or REST `PATCH`).
  3. Clean `app/` using standardized markers:
     - Inline block: `// @statguard-flag-select-start: <flag>` ... `// @statguard-flag-variant: active|<key>` ... `// @statguard-flag-variant-end` ... `// @statguard-flag-select-end: <flag>` (delete `active` and losing variant blocks; unwrap winning variant body).
     - Variant file line 1: `// @statguard-flag-only-for: <variant_key>` (delete losing files, strip marker from winning file).
     - Experiment test file line 1: `// @statguard-flag-only-during-experiment: <flag>` (delete file).
  4. Verify `rg <flag> app/` returns `0` matches and `npm run build && npm test` passes inside `app/`.
  5. Create branch `chore/retire-<kebab-flag>`, commit, and execute `gh pr create` (unless `--skip-pr` or `--dry-run`).
