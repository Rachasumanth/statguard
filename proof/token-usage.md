# Track 04 Token-Efficiency Measurement (`cl100k_base`)

Apples-to-apples comparison measured across the exact **6 Flagsmith API endpoints** queried by `doctor.sh`, `check_experiment.sh`, `evaluate_gate.sh`, and `ship_and_clean.sh --dry-run` using `tiktoken` (`cl100k_base`).

## Comparison Summary

| Workflow | Payload Tokens | Skill Instruction Tokens (`SKILL.md`) | Total Context Tokens | Payload Bytes |
| :--- | ---: | ---: | ---: | ---: |
| Unassisted Multi-Endpoint Raw Flagsmith JSON (6 endpoints) | 1960 | 0 | 1960 | 6859 |
| `flagsmith-statguard-ship` (inspect + gate) | 353 | 326 | 679 | 1044 |
| `flagsmith-statguard-ship` (full cycle w/ `doctor` + `ship --dry-run`) | 500 | 326 | 826 | 1641 |

## Itemized Token Breakdown (`cl100k_base`)

- `SKILL.md` (input instructions): **326** tokens
- `doctor.sh --json` (preflight output): **82** tokens
- `check_experiment.sh` (output): **141** tokens
- `evaluate_gate.sh --json` (output): **212** tokens
- `ship_and_clean.sh --dry-run --json` (output): **65** tokens
- **Full-Cycle Total (Instructions + Doctor + Check + Eval + Ship Dry-Run)**: **826** tokens (vs **1960** unassisted raw endpoints; **57.86%** total context reduction, **81.99%** inspect+gate payload reduction; **744** tokens / **62.04%** reduction without `doctor`)

- **Live Cloud Read-Only 6-Endpoint Parity** (anonymized exp `1712`): **1,563** raw tokens (`5,075` bytes) across the same 6 endpoints
- **Per-Endpoint Raw Token Breakdown (6 endpoints)**:
  - `/api/v1/environments/fs_sandbox_client_key/`: 73 tokens (249 bytes)
  - `/api/v1/environments/fs_sandbox_client_key/warehouse-connections/`: 130 tokens (394 bytes)
  - `/api/v1/environments/fs_sandbox_client_key/experiment-metrics/`: 348 tokens (1210 bytes)
  - `/api/v1/projects/1/features/1/`: 219 tokens (790 bytes)
  - `/api/v1/environments/fs_sandbox_client_key/experiments/1/`: 527 tokens (1751 bytes)
  - `/api/v1/environments/fs_sandbox_client_key/experiments/1/results/`: 663 tokens (2465 bytes)
