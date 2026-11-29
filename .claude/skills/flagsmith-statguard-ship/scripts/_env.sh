#!/usr/bin/env bash
# Shared portable environment, mode auto-detection, auth-scheme, and Flagsmith CLI v2+ helpers.
# Never prints or logs secret tokens.

set -euo pipefail

statguard_find_repo_root() {
  local script_dir
  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [[ -f "${script_dir}/../../../../docs/CONTRACTS.md" ]]; then
    (cd "${script_dir}/../../../.." && pwd)
  elif git rev-parse --show-toplevel >/dev/null 2>&1; then
    git rev-parse --show-toplevel
  else
    pwd
  fi
}

statguard_is_placeholder() {
  local val="${1:-}"
  val="${val#"${val%%[![:space:]]*}"}"
  val="${val%"${val##*[![:space:]]}"}"
  [[ -z "${val}" || "${val}" == your_* || "${val}" == \<* || "${val}" == "<REDACTED>" ]]
}

statguard_is_sandbox_literal() {
  local val="${1:-}"
  [[ "${val}" == fs_sandbox_* || "${val}" == ser.fs_sandbox_* ]]
}

statguard_read_env_file_var() {
  local env_file="$1"
  local target_key="$2"
  [[ -f "${env_file}" ]] || return 0

  while IFS= read -r raw_line || [[ -n "${raw_line}" ]]; do
    local line key val
    # Strip CRLF so Windows-edited .env files parse cleanly without trailing '\r' in values.
    raw_line="${raw_line%$'\r'}"
    line="${raw_line#"${raw_line%%[![:space:]]*}"}"
    [[ -z "${line}" || "${line}" == \#* ]] && continue
    if [[ "${line}" == export[[:space:]]* ]]; then
      line="${line#export}"
      line="${line#"${line%%[![:space:]]*}"}"
    fi
    [[ "${line}" == *=* ]] || continue
    key="${line%%=*}"
    key="${key%"${key##*[![:space:]]}"}"
    [[ "${key}" == "${target_key}" ]] || continue
    val="${line#*=}"
    val="${val#"${val%%[![:space:]]*}"}"
    val="${val%"${val##*[![:space:]]}"}"
    if [[ "${val}" == \"*\" && "${val}" == *\" && ${#val} -ge 2 ]]; then
      val="${val:1:${#val}-2}"
    elif [[ "${val}" == \'*\' && "${val}" == *\' && ${#val} -ge 2 ]]; then
      val="${val:1:${#val}-2}"
    fi
    printf '%s\n' "${val}"
    return 0
  done < "${env_file}"
}

statguard_load_env_file_if_unset() {
  local env_file="$1"
  [[ -f "${env_file}" ]] || return 0

  while IFS= read -r raw_line || [[ -n "${raw_line}" ]]; do
    local line key val
    raw_line="${raw_line%$'\r'}"
    line="${raw_line#"${raw_line%%[![:space:]]*}"}"
    [[ -z "${line}" || "${line}" == \#* ]] && continue
    if [[ "${line}" == export[[:space:]]* ]]; then
      line="${line#export}"
      line="${line#"${line%%[![:space:]]*}"}"
    fi
    [[ "${line}" == *=* ]] || continue
    key="${line%%=*}"
    key="${key%"${key##*[![:space:]]}"}"
    [[ "${key}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    val="${line#*=}"
    val="${val#"${val%%[![:space:]]*}"}"
    val="${val%"${val##*[![:space:]]}"}"
    if [[ "${val}" == \"*\" && "${val}" == *\" && ${#val} -ge 2 ]]; then
      val="${val:1:${#val}-2}"
    elif [[ "${val}" == \'*\' && "${val}" == *\' && ${#val} -ge 2 ]]; then
      val="${val:1:${#val}-2}"
    fi
    if [[ -z "${!key+x}" ]]; then
      export "${key}=${val}"
    fi
  done < "${env_file}"
}

statguard_host_suffix() {
  local admin_url="$1"
  local host_port sanitized
  host_port="${admin_url#http://}"
  host_port="${host_port#https://}"
  host_port="${host_port%%/*}"
  sanitized="${host_port//./_}"
  sanitized="${sanitized//:/_}"
  sanitized="${sanitized//-/__}"
  echo "${sanitized}"
}

statguard_normalize_url() {
  local url="${1:-}"
  url="${url%/}"
  url="${url%/api/v1}"
  url="${url%/api}"
  url="${url%/}"
  echo "${url}"
}

# Resolve mode precedence without letting `.env.sandbox` silently shadow `.env`:
#   1) shell STATGUARD_MODE -> 2) `.env` keys/URLs -> 3) shell keys/URLs -> 4) `.env.sandbox` -> cloud.
statguard_default_mode() {
  local repo_root="$1"
  local env_file="${repo_root}/.env"
  if [[ ! -f "${env_file}" && -f ".env" ]]; then
    env_file=".env"
  fi

  # 1. Explicit process env wins
  if [[ -n "${STATGUARD_MODE:-}" ]] && ! statguard_is_placeholder "${STATGUARD_MODE}"; then
    echo "${STATGUARD_MODE,,}"
    return 0
  fi

  # 2. Check .env BEFORE falling back to .env.sandbox (fixes chicken-and-egg default)
  if [[ -f "${env_file}" ]]; then
    local file_mode
    file_mode="$(statguard_read_env_file_var "${env_file}" "STATGUARD_MODE")"
    if [[ -n "${file_mode}" ]] && ! statguard_is_placeholder "${file_mode}"; then
      echo "${file_mode,,}"
      return 0
    fi

    local f_admin f_api f_key f_acc f_env f_cli f_vite has_real_key="0"
    f_admin="$(statguard_normalize_url "$(statguard_read_env_file_var "${env_file}" "FLAGSMITH_ADMIN_API_URL")")"
    f_api="$(statguard_read_env_file_var "${env_file}" "FLAGSMITH_API_URL")"
    f_key="$(statguard_read_env_file_var "${env_file}" "FLAGSMITH_API_KEY")"
    f_acc="$(statguard_read_env_file_var "${env_file}" "FLAGSMITH_ACCESS_TOKEN")"
    f_env="$(statguard_read_env_file_var "${env_file}" "FLAGSMITH_ENVIRONMENT_KEY")"
    f_cli="$(statguard_read_env_file_var "${env_file}" "FLAGSMITH_CLIENT_KEY")"
    f_vite="$(statguard_read_env_file_var "${env_file}" "VITE_FLAGSMITH_ENV_KEY")"

    for cand in "${f_key}" "${f_acc}" "${f_env}" "${f_cli}" "${f_vite}"; do
      if ! statguard_is_placeholder "${cand}" && ! statguard_is_sandbox_literal "${cand}"; then
        has_real_key="1"
        break
      fi
    done

    local eff_url=""
    if ! statguard_is_placeholder "${f_admin}"; then
      eff_url="${f_admin}"
    elif ! statguard_is_placeholder "${f_api}" && [[ "${f_api}" != *"edge.api.flagsmith.com"* ]]; then
      eff_url="$(statguard_normalize_url "${f_api}")"
    fi

    if [[ -n "${eff_url}" && "${eff_url}" != "https://api.flagsmith.com" ]]; then
      if [[ "${has_real_key}" == "1" || ( "${eff_url}" != "http://127.0.0.1:8000" && "${eff_url}" != "http://localhost:8000" ) ]]; then
        echo "oss"
        return 0
      fi
    fi
    if [[ "${has_real_key}" == "1" ]]; then
      echo "cloud"
      return 0
    fi
  fi

  # 3. Check process env for explicit non-sandbox credentials/URL before falling back to .env.sandbox
  local e_admin="" e_key=""
  if ! statguard_is_placeholder "${FLAGSMITH_ADMIN_API_URL:-}"; then
    e_admin="$(statguard_normalize_url "${FLAGSMITH_ADMIN_API_URL}")"
  elif ! statguard_is_placeholder "${FLAGSMITH_API_URL:-}" && [[ "${FLAGSMITH_API_URL}" != *"edge.api.flagsmith.com"* ]]; then
    e_admin="$(statguard_normalize_url "${FLAGSMITH_API_URL}")"
  fi
  for cand in "${FLAGSMITH_API_KEY:-}" "${FLAGSMITH_ACCESS_TOKEN:-}" "${FLAGSMITH_ENVIRONMENT_KEY:-}" "${FLAGSMITH_CLIENT_KEY:-}" "${VITE_FLAGSMITH_ENV_KEY:-}"; do
    if ! statguard_is_placeholder "${cand}" && ! statguard_is_sandbox_literal "${cand}"; then
      e_key="1"
      break
    fi
  done
  if [[ -n "${e_admin}" && "${e_admin}" != "https://api.flagsmith.com" ]]; then
    if [[ "${e_key}" == "1" || ( "${e_admin}" != "http://127.0.0.1:8000" && "${e_admin}" != "http://localhost:8000" ) ]]; then
      echo "oss"
      return 0
    fi
  fi
  if [[ "${e_key}" == "1" ]]; then
    echo "cloud"
    return 0
  fi

  # 4. Sandbox only when explicitly targeted or .env lacks non-sandbox credentials and .env.sandbox exists
  if [[ -f "${repo_root}/.env.sandbox" ]]; then
    echo "sandbox"
  else
    echo "cloud"
  fi
}

statguard_init_env() {
  local mode="${1:-}"
  local repo_root="${2:-$(statguard_find_repo_root)}"
  if [[ -z "${mode}" ]]; then
    mode="$(statguard_default_mode "${repo_root}")"
  fi
  mode="${mode,,}"
  case "${mode}" in
    cloud|oss|sandbox) ;;
    *)
      echo "Error: invalid STATGUARD_MODE '${mode}' (expected cloud, oss, or sandbox)." >&2
      return 1
      ;;
  esac
  export STATGUARD_MODE="${mode}"

  if [[ "${mode}" == "cloud" ]]; then
    statguard_load_env_file_if_unset "${repo_root}/.env"
  elif [[ "${mode}" == "oss" ]]; then
    if [[ -f "${repo_root}/.env" ]]; then
      statguard_load_env_file_if_unset "${repo_root}/.env"
    elif [[ -f "${repo_root}/.env.oss" ]]; then
      statguard_load_env_file_if_unset "${repo_root}/.env.oss"
    fi
  else
    statguard_load_env_file_if_unset "${repo_root}/.env.sandbox"
    statguard_load_env_file_if_unset "${repo_root}/.env"
  fi

  local admin_url="${FLAGSMITH_ADMIN_API_URL:-}"
  if statguard_is_placeholder "${admin_url}"; then
    local sdk_url="${FLAGSMITH_API_URL:-}"
    if ! statguard_is_placeholder "${sdk_url}" && [[ "${sdk_url}" != *"edge.api.flagsmith.com"* ]]; then
      admin_url="${sdk_url}"
    elif [[ "${mode}" == "cloud" ]]; then
      admin_url="https://api.flagsmith.com"
    elif [[ "${mode}" == "oss" ]]; then
      admin_url="http://localhost:8000"
    else
      admin_url="http://${SANDBOX_HOST:-127.0.0.1}:${SANDBOX_PORT:-8000}"
    fi
  fi
  admin_url="$(statguard_normalize_url "${admin_url}")"
  export FLAGSMITH_ADMIN_API_URL="${admin_url}"
}

statguard_resolve_env_key() {
  local explicit_key="${1:-}"
  local admin_url="${FLAGSMITH_ADMIN_API_URL:-https://api.flagsmith.com}"
  local scoped_env=""
  if [[ "${admin_url}" != "https://api.flagsmith.com" ]]; then
    local suffix
    suffix="$(statguard_host_suffix "${admin_url}")"
    scoped_env="FLAGSMITH_ENVIRONMENT_KEY_${suffix}"
  fi

  local candidates=()
  [[ -n "${explicit_key}" ]] && candidates+=("${explicit_key}")
  if [[ "${admin_url}" != "https://api.flagsmith.com" && -n "${scoped_env}" ]]; then
    candidates+=("${!scoped_env:-}")
  fi
  candidates+=(
    "${FLAGSMITH_ENVIRONMENT_KEY:-}"
    "${FLAGSMITH_CLIENT_KEY:-}"
    "${VITE_FLAGSMITH_ENV_KEY:-}"
    "${FLAGSMITH_ENVIRONMENT:-}"
  )
  if [[ "${admin_url}" == "https://api.flagsmith.com" && -n "${scoped_env}" ]]; then
    candidates+=("${!scoped_env:-}")
  fi

  local key=""
  for cand in "${candidates[@]}"; do
    if ! statguard_is_placeholder "${cand}"; then
      key="${cand}"
      break
    fi
  done

  if [[ -z "${key}" && -f "flagsmith.json" ]] && command -v jq >/dev/null 2>&1; then
    local fj_key
    fj_key="$(jq -r '.environment // .environment_key // empty' flagsmith.json 2>/dev/null || true)"
    if ! statguard_is_placeholder "${fj_key}"; then
      key="${fj_key}"
    fi
  fi
  if [[ -z "${key}" && "${STATGUARD_MODE:-cloud}" == "sandbox" ]]; then
    key="fs_sandbox_client_key"
  fi
  if [[ -z "${key}" ]]; then
    echo "Error: missing Flagsmith environment key (--env-key or FLAGSMITH_ENVIRONMENT_KEY)." >&2
    return 1
  fi
  echo "${key}"
}

statguard_flagsmith_bin() {
  if command -v flagsmith >/dev/null 2>&1; then
    command -v flagsmith
  elif [[ -x "${HOME}/.local/bin/flagsmith" ]]; then
    echo "${HOME}/.local/bin/flagsmith"
  else
    echo "Error: flagsmith CLI v2+ not found in PATH." >&2
    return 1
  fi
}

# Run Flagsmith CLI v2+ in an isolated subshell env with FLAGSMITH_AUTH_SCHEME (auto|api-key|bearer).
# Supports dotted Master API keys, OAuth/Bearer tokens, flagsmith login sessions, and non-dotted OSS Api-Keys.
statguard_exec_flagsmith() {
  local script_dir
  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  local admin_url="${FLAGSMITH_ADMIN_API_URL}"
  local mode="${STATGUARD_MODE:-cloud}"
  local auth_scheme="${FLAGSMITH_AUTH_SCHEME:-auto}"
  auth_scheme="${auth_scheme,,}"
  auth_scheme="${auth_scheme//_/-}"

  local suffix="" scoped_api="" scoped_acc="" token="" token_source=""
  if [[ "${admin_url}" != "https://api.flagsmith.com" ]]; then
    suffix="$(statguard_host_suffix "${admin_url}")"
    scoped_api="FLAGSMITH_API_KEY_${suffix}"
    scoped_acc="FLAGSMITH_ACCESS_TOKEN_${suffix}"
    for pair in "${scoped_api}:api_key" "${scoped_acc}:access_token" "FLAGSMITH_API_KEY:api_key" "FLAGSMITH_ACCESS_TOKEN:access_token"; do
      local var_name="${pair%%:*}"
      local src="${pair#*:}"
      local val="${!var_name:-}"
      if ! statguard_is_placeholder "${val}"; then
        token="${val}"
        token_source="${src}"
        break
      fi
    done
  else
    for pair in "FLAGSMITH_API_KEY:api_key" "FLAGSMITH_ACCESS_TOKEN:access_token"; do
      local var_name="${pair%%:*}"
      local src="${pair#*:}"
      local val="${!var_name:-}"
      if ! statguard_is_placeholder "${val}"; then
        token="${val}"
        token_source="${src}"
        break
      fi
    done
  fi

  if [[ -z "${token}" && "${mode}" == "sandbox" ]]; then
    token="fs_sandbox_admin_token"
    token_source="api_key"
  fi

  local wire_scheme="bearer"
  case "${auth_scheme}" in
    bearer)
      wire_scheme="bearer"
      ;;
    api-key|apikey)
      wire_scheme="api-key"
      ;;
    auto|"")
      # Treat explicit access tokens, server keys (`ser.*`), and JWTs (`eyJ*`) as Bearer tokens;
      # dotted Master API keys and OSS API keys use `Api-Key`.
      if [[ "${token_source}" == "access_token" || "${token}" == ser.* || "${token}" == eyJ* ]]; then
        wire_scheme="bearer"
      elif [[ "${token}" == *.* ]]; then
        wire_scheme="api-key"
      elif [[ "${mode}" == "sandbox" ]]; then
        wire_scheme="bearer"
      else
        wire_scheme="api-key"
      fi
      ;;
    *)
      echo "Error: invalid FLAGSMITH_AUTH_SCHEME '${auth_scheme}' (expected auto, api-key, or bearer)." >&2
      return 1
      ;;
  esac

  local resolved_env="" env_candidates=()
  if [[ -n "${suffix}" ]]; then
    local scoped_env_var="FLAGSMITH_ENVIRONMENT_KEY_${suffix}"
    env_candidates+=("${!scoped_env_var:-}")
  fi
  env_candidates+=("${FLAGSMITH_ENVIRONMENT_KEY:-}" "${FLAGSMITH_CLIENT_KEY:-}" "${VITE_FLAGSMITH_ENV_KEY:-}" "${FLAGSMITH_ENVIRONMENT:-}")
  for cand in "${env_candidates[@]}"; do
    if ! statguard_is_placeholder "${cand}"; then
      resolved_env="${cand}"
      break
    fi
  done

  # WHY: Flagsmith CLI v2.0.0 rejects `FLAGSMITH_API_KEY` tokens without `{prefix}.{secret}` dot syntax.
  # Self-hosted OSS Master API keys often lack a dot; route `api` calls via stdlib HTTP + jq so
  # `Authorization: Api-Key <token>` works identically without leaking tokens in process args/logs.
  if [[ -n "${token}" && "${wire_scheme}" == "api-key" && ( "${token}" != *.* || "${token}" == ser.* ) ]]; then
    if [[ "${1:-}" == "api" ]]; then
      shift
      _SG_TOKEN="${token}" _SG_SCHEME="Api-Key" _SG_ENV_KEY="${resolved_env}" \
        python3 "${script_dir}/_statguard_lib.py" http-api "$@" --api-url "${admin_url}"
      return $?
    else
      echo "Error: Flagsmith CLI v2 requires dotted {prefix}.{secret} for '${1:-cmd}'; use API fallback." >&2
      return 1
    fi
  fi

  local flagsmith_bin
  flagsmith_bin="$(statguard_flagsmith_bin)"

  # Run `flagsmith` in a scrubbed subshell with host-scoped env vars (`FLAGSMITH_API_KEY_<host>_<port>`)
  # because Flagsmith CLI v2+ ignores unscoped `FLAGSMITH_API_KEY` when `--api-url` is non-default.
  (
    while IFS='=' read -r k _; do
      if [[ "${k}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && \
         [[ "${k}" == FLAGSMITH_API_KEY* || "${k}" == FLAGSMITH_ACCESS_TOKEN* || "${k}" == FLAGSMITH_API_URL || "${k}" == FLAGSMITH_ENVIRONMENT* ]]; then
        unset "${k}"
      fi
    done < <(env)

    export FLAGSMITH_API_URL="${admin_url}"
    if [[ -n "${resolved_env}" ]]; then
      export FLAGSMITH_ENVIRONMENT="${resolved_env}"
      if [[ -n "${suffix}" ]]; then
        export "FLAGSMITH_ENVIRONMENT_KEY_${suffix}=${resolved_env}"
      else
        export FLAGSMITH_ENVIRONMENT_KEY="${resolved_env}"
      fi
    fi

    if [[ -n "${token}" ]]; then
      if [[ "${wire_scheme}" == "api-key" ]]; then
        if [[ -n "${scoped_api}" ]]; then
          export "${scoped_api}=${token}"
        else
          export FLAGSMITH_API_KEY="${token}"
        fi
      else
        if [[ -n "${scoped_acc}" ]]; then
          export "${scoped_acc}=${token}"
        else
          export FLAGSMITH_ACCESS_TOKEN="${token}"
        fi
      fi
    fi

    exec "${flagsmith_bin}" "$@" --api-url "${admin_url}" --no-input
  )
}

statguard_has_cli() {
  local repo_root="${1:-$(statguard_find_repo_root)}"
  if command -v statguard >/dev/null 2>&1; then
    return 0
  elif [[ -x "${repo_root}/agent/.venv/bin/statguard" ]]; then
    return 0
  elif [[ -x "${repo_root}/agent/.venv/bin/python" ]] && "${repo_root}/agent/.venv/bin/python" -c "import statguard_agent" >/dev/null 2>&1; then
    return 0
  fi
  return 1
}

statguard_run_cli() {
  local repo_root="$1"
  shift
  if command -v statguard >/dev/null 2>&1; then
    statguard "$@"
  elif [[ -x "${repo_root}/agent/.venv/bin/statguard" ]]; then
    "${repo_root}/agent/.venv/bin/statguard" "$@"
  elif [[ -x "${repo_root}/agent/.venv/bin/python" ]]; then
    "${repo_root}/agent/.venv/bin/python" -m statguard_agent "$@"
  else
    PYTHONPATH="${repo_root}/agent${PYTHONPATH:+:${PYTHONPATH}}" python3 -m statguard_agent "$@"
  fi
}

statguard_resolve_app_dir() {
  local repo_root="$1"
  local explicit_dir="${2:-}"
  if [[ -n "${explicit_dir}" ]]; then
    if [[ ! -d "${explicit_dir}" ]]; then
      echo "Error: --app-dir '${explicit_dir}' does not exist." >&2
      return 1
    fi
    (cd "${explicit_dir}" && pwd)
  elif [[ -d "${repo_root}/app" ]]; then
    echo "${repo_root}/app"
  else
    echo ""
  fi
}
