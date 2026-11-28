# Track 04 Token-Efficiency Measurement (`cl100k_base`)

Measured against live Sandbox API payloads using `tiktoken` (`cl100k_base`).

## Comparison Summary

| Workflow | Payload Tokens | Skill Instruction Tokens | Total Context Tokens | Payload Bytes |
| :--- | ---: | ---: | ---: | ---: |
| Unassisted Multi-Endpoint Raw Flagsmith JSON | 1522 | 0 | 1522 | 5471 |
| `flagsmith-statguard-ship` (`--json --jq` + `statguard`) | 971 | 1636 | 2607 | 3164 |

- **Data Payload Token Reduction**: **36.2%** (1522 -> 971 tokens; saved 551 tokens per evaluation cycle)
- **Per-Endpoint Raw Token Breakdown**:
  - `/api/v1/environments/fs_sandbox_client_key/`: 73 tokens (249 bytes)
  - `/api/v1/projects/1/features/`: 249 tokens (983 bytes)
  - `/api/v1/environments/fs_sandbox_client_key/experiments/1/`: 527 tokens (1751 bytes)
  - `/api/v1/environments/fs_sandbox_client_key/experiments/1/results/`: 663 tokens (2465 bytes)
  - `/api/v1/environments/fs_sandbox_client_key/experiments/1/exposures/`: 10 tokens (23 bytes)
