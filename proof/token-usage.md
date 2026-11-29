# Track 04 Token-Efficiency Measurement (`cl100k_base`)

Measured against live Sandbox API payloads using `tiktoken` (`cl100k_base`).

## Comparison Summary

| Workflow | Payload Tokens | Skill Instruction Tokens (`SKILL.md`) | Total Context Tokens | Payload Bytes |
| :--- | ---: | ---: | ---: | ---: |
| Unassisted Multi-Endpoint Raw Flagsmith JSON | 1522 | 0 | 1522 | 5471 |
| `flagsmith-statguard-ship` (inspect + gate) | 284 | 294 | 578 | 844 |
| `flagsmith-statguard-ship` (full cycle w/ `ship --dry-run`) | 338 | 294 | 632 | 1061 |

## Itemized Token Breakdown (`cl100k_base`)

- `SKILL.md` (input instructions): **294** tokens
- `check_experiment.sh` (output): **131** tokens
- `evaluate_gate.sh --json` (output): **153** tokens
- `ship_and_clean.sh --dry-run --json` (output): **54** tokens
- **Full-Cycle Total (Instructions + All 3 Script Outputs)**: **632** tokens (vs **1522** unassisted raw endpoints; **58.48%** total context reduction, **81.34%** inspect+gate payload reduction)
- **Per-Endpoint Raw Token Breakdown**:
  - `/api/v1/environments/fs_sandbox_client_key/`: 73 tokens (249 bytes)
  - `/api/v1/projects/1/features/`: 249 tokens (983 bytes)
  - `/api/v1/environments/fs_sandbox_client_key/experiments/1/`: 527 tokens (1751 bytes)
  - `/api/v1/environments/fs_sandbox_client_key/experiments/1/results/`: 663 tokens (2465 bytes)
  - `/api/v1/environments/fs_sandbox_client_key/experiments/1/exposures/`: 10 tokens (23 bytes)
