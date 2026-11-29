# Self-Hosted Open-Source Flagsmith Deployment (`deploy/`)

Run **StatGuard** against a real self-hosted **OSS Flagsmith `v2.295.2`** instance backed by **PostgreSQL 15** (`EXPERIMENTATION_ENABLED=true`, `USE_POSTGRES_FOR_ANALYTICS=true`, dedicated task processor) in one command:

```bash
./scripts/setup/setup_oss.sh
```

## What `setup_oss.sh` Does

1. Generates ephemeral local container/bootstrap credentials into gitignored `.env.oss` (`chmod 600`, never committed to git).
2. Starts `deploy/docker-compose.oss.yml` (`postgres:15-alpine` + `flagsmith/flagsmith:2.295.2` migration, web/API server on `http://127.0.0.1:8000`, and `run-task-processor`).
3. Idempotently bootstraps an admin account, organisation, project, `Development` environment, Flagsmith Postgres warehouse connection (`config: {"source": "flagsmith_database"}`), and Organisation Master API Key (`Api-Key`).
4. Runs `python3 scripts/setup/provision_flagsmith.py --mode oss --env-file .env.oss` to create `workspace_onboarding_mode` (`blank_canvas` + keyed `preloaded_starter`), `first_run_completed`, `session_reset_or_error`, and the running 50/50 experiment.

## Manual Verification Against OSS Flagsmith

```bash
# Check experiment health & preflight doctor
statguard --mode oss doctor
statguard --mode oss evaluate --experiment-id 1 --json

# Or via the standalone Track 04 Agent Skill
./.claude/skills/flagsmith-statguard-ship/scripts/doctor.sh --mode oss --experiment-id 1
./.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh --mode oss --experiment-id 1 --json

# Launch the web app pointed at OSS Flagsmith
set -a && source .env.oss && set +a
cd app && npm run dev -- --host 127.0.0.1 --port 5173
```

> **Note on `inference: null` in Self-Hosted OSS**:
> Even before Flagsmith's background task processor populates `inference` (or on OSS setups without an external cloud data warehouse), StatGuard automatically computes identical Welch/Bayesian credible intervals and SRM from raw variation counts (`n`, `sum`, `sum_squares`), transparently tagged `inference_source: "local_oss_fallback"`.
