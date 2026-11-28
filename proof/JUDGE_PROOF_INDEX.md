# StatGuard + Workspace Sandbox — Judge Proof Index

Every artifact below was generated deterministically and filtered through `tests/redactor.py`.

| # | Judge Requirement | Artifact Path(s) | Verified Assertion |
| :--- | :--- | :--- | :--- |
| 1 | Track 01 UI Variants & Offline Fallback (`1440x900`) | `proof/screenshots/control-blank-canvas.png`<br>`proof/screenshots/treatment-preloaded-starter.png`<br>`proof/screenshots/offline-fallback.png` | Distinct `blank_canvas` vs `preloaded_starter` UIs + `DEFAULT_FLAGS` fallback with `flagsmith-status-footer` |
| 2 | A/A Baseline Sanity Check | `proof/aa-baseline.json`<br>`proof/aa-baseline.log` | ~50/50 exposures, `srm_p_value >= 0.001`, `BLOCKED_INCONCLUSIVE` |
| 3 | Track 02 Bayesian Mirage Refusal (`n=502`) | `proof/bayesian-mirage-block.json`<br>`proof/bayesian-mirage-block.log` | Exit `2` (`BLOCKED_INCONCLUSIVE`) despite ~84% win prob because 95% CI crosses 0 + `additional_sessions_needed_per_arm` |
| 4 | Track 02 Guardrail Regression Refusal (`n=800`) | `proof/guardrail-block.json`<br>`proof/guardrail-block.log` | Exit `2` (`BLOCKED_GUARDRAIL`) even when primary metric clears zero |
| 5 | Converged Ship + `APPROVE` Gate + Dead-Code Cleanup | `proof/converged-ship.log`<br>`proof/dead-code-cleanup.diff`<br>`proof/cleanup-pr.json` | Interactive `APPROVE` completes experiment, archives flag, `rg workspace_onboarding_mode app/` = 0 hits, `npm run build && npm test` pass |
| 6 | Track 04 `agentskills.io` Validation | `proof/skills-ref-validate.log` | `validate` and `read-properties` pass with exit `0` |
| 7 | Track 04 Token Efficiency (`cl100k_base`) | `proof/token-usage.json`<br>`proof/token-usage.md` | Exact `tiktoken` comparison of raw multi-endpoint Flagsmith JSON vs `--json --jq` scripts |
| 8 | Git & Secret Security Audit | `proof/git-security-audit.log` | `.env` / `.env.sandbox` ignored; 0 secrets in working tree, `proof/`, `README.md`, or `git log -p` |
| 9 | Flagsmith Cloud Read-Only Health Check | `proof/cloud-health.log` | Non-destructive verification of live Flagsmith Cloud environment & warehouse status |
