#!/usr/bin/env bash
set -euo pipefail

# One-command bootstrap & seed for Self-Hosted Open-Source Flagsmith (flagsmith/flagsmith:2.295.2).
# Never commits or prints API tokens/secrets. Writes runtime config to gitignored `.env.oss` (or --env-file).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
COMPOSE_FILE="$REPO_ROOT/deploy/docker-compose.oss.yml"
LOCAL_BIN="$HOME/.local/bin"
export PATH="$LOCAL_BIN:$PATH"

ENV_FILE="$REPO_ROOT/.env.oss"
PORT="${FLAGSMITH_OSS_PORT:-8000}"
SKIP_UP=0
SEED_TRAFFIC=""

usage() {
  cat <<'EOF'
Usage: scripts/setup/setup_oss.sh [options]

Options:
  --env-file PATH        Target env file to read/write (default: .env.oss, gitignored)
  --port PORT            Host port for Flagsmith OSS (default: 8000)
  --no-up                Skip `docker compose up -d` (assume Flagsmith OSS is already running)
  --seed-traffic MODE    Optional traffic simulation mode after provisioning (e.g. smoke|converged)
  -h, --help             Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file)
      ENV_FILE="$2"
      shift 2
      ;;
    --port)
      PORT="$2"
      shift 2
      ;;
    --no-up)
      SKIP_UP=1
      shift
      ;;
    --seed-traffic)
      SEED_TRAFFIC="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[setup_oss] ERROR: Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

log() {
  printf '[setup_oss] %s\n' "$*"
}

fail() {
  printf '[setup_oss] ERROR: %s\n' "$*" >&2
  exit 1
}

require_cmd() {
  local cmd="$1"
  local hint="$2"
  command -v "$cmd" >/dev/null 2>&1 || fail "'$cmd' is required. $hint"
}

require_cmd python3 "Install Python >= 3.11."
require_cmd curl "Install curl."
require_cmd jq "Install jq."
require_cmd flagsmith "Install Flagsmith CLI v2+ via scripts/setup/setup.sh."

if [[ "$SKIP_UP" -eq 0 ]]; then
  require_cmd docker "Install Docker Engine / Docker Desktop to run deploy/docker-compose.oss.yml."
  docker compose version >/dev/null 2>&1 || fail "'docker compose' plugin is required."
fi

[[ -f "$COMPOSE_FILE" ]] || fail "Missing compose file at $COMPOSE_FILE"

mkdir -p "$(dirname "$ENV_FILE")"
if [[ ! -f "$ENV_FILE" ]]; then
  log "Initializing gitignored OSS env file ($ENV_FILE) with generated local secrets..."
  python3 - "$ENV_FILE" "$PORT" <<'PY'
import secrets
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
port = sys.argv[2]
db_pw = secrets.token_hex(16)
django_secret = secrets.token_hex(24)
wh_secret = secrets.token_hex(24)
admin_pw = f"SgOss_{secrets.token_hex(10)}!"

content = f"""# Local Self-Hosted OSS Flagsmith Configuration (gitignored via .env.*)
STATGUARD_MODE=oss
FLAGSMITH_AUTH_SCHEME=api-key
STATGUARD_ALLOW_PROD=false

# Docker Compose Postgres & Flagsmith internal secrets (auto-generated locally)
FLAGSMITH_OSS_PORT={port}
FLAGSMITH_DOMAIN=127.0.0.1:{port}
FLAGSMITH_DB_USER=flagsmith
FLAGSMITH_DB_PASSWORD={db_pw}
FLAGSMITH_DB_NAME=flagsmith
DJANGO_SECRET_KEY={django_secret}
WAREHOUSE_CREDENTIALS_SECRET={wh_secret}
OSS_ADMIN_EMAIL=statguard-oss@example.local
OSS_ADMIN_PASSWORD={admin_pw}

# Flagsmith Endpoints
FLAGSMITH_API_URL=http://127.0.0.1:{port}/api/v1/
FLAGSMITH_EVENTS_URL=http://127.0.0.1:{port}/api/
FLAGSMITH_ADMIN_API_URL=http://127.0.0.1:{port}
VITE_FLAGSMITH_API_URL=http://127.0.0.1:{port}/api/v1/
VITE_FLAGSMITH_EVENTS_URL=http://127.0.0.1:{port}/api/
VITE_FLAGSMITH_FLAG_NAME=workspace_onboarding_mode

# Populated automatically during setup_oss.sh bootstrap
FLAGSMITH_CLIENT_KEY=your_client_side_environment_key
FLAGSMITH_ENVIRONMENT_KEY=your_client_side_environment_key
VITE_FLAGSMITH_ENV_KEY=your_client_side_environment_key
FLAGSMITH_API_KEY=your_organisation_api_token
FLAGSMITH_API_KEY_127_0_0_1_{port}=your_organisation_api_token
FLAGSMITH_ENVIRONMENT_KEY_127_0_0_1_{port}=your_client_side_environment_key
FLAGSMITH_FEATURE_NAME=workspace_onboarding_mode
"""
env_path.write_text(content, encoding="utf-8")
env_path.chmod(0o600)
PY
fi

if [[ "$SKIP_UP" -eq 0 ]]; then
  log "Starting OSS Flagsmith (flagsmith/flagsmith:2.295.2 + postgres:15-alpine)..."
  FLAGSMITH_OSS_PORT="$PORT" docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d
fi

BASE_URL="http://127.0.0.1:${PORT}"
log "Waiting for OSS Flagsmith API readiness at ${BASE_URL}..."
ready=0
for _ in $(seq 1 60); do
  if curl -fsS -o /dev/null "${BASE_URL}/api/v1/flags/" 2>/dev/null || curl -fsS -o /dev/null "${BASE_URL}/health" 2>/dev/null; then
    ready=1
    break
  fi
  # /api/v1/flags/ returns 401 when no X-Environment-Key is sent, which still proves Django is serving.
  code="$(curl -s -o /dev/null -w '%{http_code}' "${BASE_URL}/api/v1/flags/" || true)"
  if [[ "$code" == "200" || "$code" == "401" || "$code" == "403" ]]; then
    ready=1
    break
  fi
  sleep 2
done
[[ "$ready" -eq 1 ]] || fail "OSS Flagsmith did not become reachable at ${BASE_URL} within 120s."

log "Bootstrapping Flagsmith OSS org, project, environment, Postgres warehouse & Master API key..."
python3 - "$ENV_FILE" "$BASE_URL" "$PORT" <<'PY'
import json
import os
import secrets
import sys
import urllib.error
import urllib.request
from pathlib import Path

env_path = Path(sys.argv[1])
base_url = sys.argv[2].rstrip("/")
port = sys.argv[3]

PLACEHOLDERS = {
    "",
    "your_client_side_environment_key",
    "your_organisation_api_token",
}


def parse_env(path: Path) -> dict[str, str]:
    vals: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


def update_env(path: Path, updates: dict[str, str]) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    rem = dict(updates)
    out: list[str] = []
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in rem:
                out.append(f"{k}={rem.pop(k)}")
                continue
        out.append(line)
    for k, v in rem.items():
        out.append(f"{k}={v}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    path.chmod(0o600)


def req(method: str, path: str, body: dict | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict | list | str]:
    hdrs = {"Accept": "application/json", "Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(f"{base_url}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = raw
        return err.code, parsed


cfg = parse_env(env_path)
env_key = cfg.get("FLAGSMITH_ENVIRONMENT_KEY", "")
api_key = cfg.get("FLAGSMITH_API_KEY", "")

# Check if existing credentials already work idempotently
if env_key not in PLACEHOLDERS and api_key not in PLACEHOLDERS:
    scheme = "Bearer" if cfg.get("FLAGSMITH_AUTH_SCHEME", "api-key").lower() == "bearer" else "Api-Key"
    status_code, _ = req("GET", f"/api/v1/environments/{env_key}/", headers={"Authorization": f"{scheme} {api_key}"})
    if status_code == 200:
        print("[setup_oss] Existing OSS API key & environment verified idempotently.")
        sys.exit(0)

email = cfg.get("OSS_ADMIN_EMAIL") or os.environ.get("OSS_ADMIN_EMAIL") or "statguard-oss@example.local"
password = cfg.get("OSS_ADMIN_PASSWORD") or os.environ.get("OSS_ADMIN_PASSWORD") or f"SgOss_{secrets.token_hex(10)}!"

# Register (ignore if already exists) then login for DRF Token
reg_status, _ = req(
    "POST",
    "/api/v1/auth/users/",
    {
        "email": email,
        "password": password,
        "re_password": password,
        "first_name": "StatGuard",
        "last_name": "OSS",
    },
)
login_status, login_body = req("POST", "/api/v1/auth/login/", {"email": email, "password": password})
if login_status != 200 or not isinstance(login_body, dict) or not login_body.get("key"):
    raise SystemExit(
        f"OSS admin login failed (register_status={reg_status}, login_status={login_status}). "
        "If this Flagsmith DB was already initialized with custom credentials, set FLAGSMITH_API_KEY and FLAGSMITH_ENVIRONMENT_KEY in .env.oss."
    )

user_auth = {"Authorization": f"Token {login_body['key']}"}

# Organisation
_, orgs_body = req("GET", "/api/v1/organisations/", headers=user_auth)
orgs = orgs_body.get("results", orgs_body) if isinstance(orgs_body, dict) else orgs_body
if orgs:
    org_id = int(orgs[0]["id"])
else:
    s, org_created = req("POST", "/api/v1/organisations/", {"name": "StatGuard OSS Org"}, headers=user_auth)
    if s not in (200, 201):
        raise SystemExit(f"Failed to create OSS organisation: status={s}")
    org_id = int(org_created["id"])

# Project
_, proj_body = req("GET", f"/api/v1/projects/?organisation={org_id}", headers=user_auth)
projects = proj_body.get("results", proj_body) if isinstance(proj_body, dict) else proj_body
if projects:
    project_id = int(projects[0]["id"])
else:
    s, proj_created = req(
        "POST",
        "/api/v1/projects/",
        {"name": "StatGuard API Contract Bench", "organisation": org_id},
        headers=user_auth,
    )
    if s not in (200, 201):
        raise SystemExit(f"Failed to create OSS project: status={s}")
    project_id = int(proj_created["id"])

# Environment
_, envs_body = req("GET", f"/api/v1/environments/?project={project_id}", headers=user_auth)
envs = envs_body.get("results", envs_body) if isinstance(envs_body, dict) else envs_body
if envs:
    env_key = str(envs[0]["api_key"])
else:
    s, env_created = req(
        "POST",
        "/api/v1/environments/",
        {"name": "Development", "project": project_id},
        headers=user_auth,
    )
    if s not in (200, 201):
        raise SystemExit(f"Failed to create OSS environment: status={s}")
    env_key = str(env_created["api_key"])

# WHY: Wire Flagsmith's internal Postgres warehouse so experiment ingestion works out-of-the-box;
# even before the task processor populates `inference`, StatGuard computes identical Bayesian stats locally.
_, wh_body = req("GET", f"/api/v1/environments/{env_key}/warehouse-connections/", headers=user_auth)
whs = wh_body.get("results", wh_body) if isinstance(wh_body, dict) else wh_body
if not whs:
    s, _ = req(
        "POST",
        f"/api/v1/environments/{env_key}/warehouse-connections/",
        {
            "warehouse_type": "postgres",
            "name": "Flagsmith Postgres Warehouse",
            "config": {"source": "flagsmith_database"},
        },
        headers=user_auth,
    )
    if s not in (200, 201):
        print(f"[setup_oss] Warning: warehouse connection creation returned {s}; local OSS fallback remains active.")

# Create Master API Key (usable via `Authorization: Api-Key <key>` and Flagsmith CLI v2+)
if api_key in PLACEHOLDERS:
    s, key_created = req(
        "POST",
        f"/api/v1/organisations/{org_id}/master-api-keys/",
        {"name": "statguard-oss-cli", "is_admin": True},
        headers=user_auth,
    )
    if s not in (200, 201) or not isinstance(key_created, dict) or not key_created.get("key"):
        raise SystemExit(f"Failed to create OSS Master API Key: status={s}")
    api_key = str(key_created["key"])

update_env(
    env_path,
    {
        "STATGUARD_MODE": "oss",
        "FLAGSMITH_AUTH_SCHEME": "api-key",
        "FLAGSMITH_CLIENT_KEY": env_key,
        "FLAGSMITH_ENVIRONMENT_KEY": env_key,
        "VITE_FLAGSMITH_ENV_KEY": env_key,
        "FLAGSMITH_API_KEY": api_key,
        f"FLAGSMITH_API_KEY_127_0_0_1_{port}": api_key,
        f"FLAGSMITH_ENVIRONMENT_KEY_127_0_0_1_{port}": env_key,
        "FLAGSMITH_PROJECT_ID": str(project_id),
        "FLAGSMITH_API_URL": f"{base_url}/api/v1/",
        "FLAGSMITH_EVENTS_URL": f"{base_url}/api/",
        "FLAGSMITH_ADMIN_API_URL": base_url,
        "VITE_FLAGSMITH_API_URL": f"{base_url}/api/v1/",
        "VITE_FLAGSMITH_EVENTS_URL": f"{base_url}/api/",
    },
)
print(f"[setup_oss] Bootstrapped OSS project={project_id} in {env_path.name} (secrets omitted).")
PY

log "Provisioning workspace_onboarding_mode experiment in OSS Flagsmith..."
python3 "$REPO_ROOT/scripts/setup/provision_flagsmith.py" --mode oss --env-file "$ENV_FILE"

if [[ -n "$SEED_TRAFFIC" ]]; then
  log "Seeding '$SEED_TRAFFIC' traffic via scripts/traffic/simulate.mjs..."
  env_key_val="$(python3 -c 'import sys; lines=open(sys.argv[1], encoding="utf-8").read().splitlines(); vals=[l.split("=",1)[1].strip().strip("\"\x27") for l in lines if l.strip().startswith("FLAGSMITH_ENVIRONMENT_KEY=")]; print(vals[0] if vals else "")' "$ENV_FILE")"
  count_val=50
  [[ "$SEED_TRAFFIC" == "converged" || "$SEED_TRAFFIC" == "guardrail" ]] && count_val=800
  [[ "$SEED_TRAFFIC" == "mirage" ]] && count_val=502
  [[ "$SEED_TRAFFIC" == "aa" ]] && count_val=600
  node "$REPO_ROOT/scripts/traffic/simulate.mjs" \
    --mode "$SEED_TRAFFIC" \
    --count "$count_val" \
    --seed 42 \
    --api-url "${BASE_URL}/api/v1/" \
    --events-url "${BASE_URL}/api/" \
    --env-key "$env_key_val" \
    --verify-stickiness \
    --json >/dev/null
  log "Seeded '$SEED_TRAFFIC' traffic ($count_val sessions)."
fi

log "OSS Flagsmith ready! UI & API: ${BASE_URL} | Env file: ${ENV_FILE}"
log "Next: statguard --mode oss doctor"
