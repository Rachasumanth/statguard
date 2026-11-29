#!/usr/bin/env bash
# Shared portable environment and host-scoped Flagsmith CLI v2+ helpers.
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

statguard_load_env_file_if_unset() {
  local env_file="$1"
  [[ -f "${env_file}" ]] || return 0

  while IFS= read -r raw_line || [[ -n "${raw_line}" ]]; do
    local line key val
    line="${raw_line#"${raw_line%%[![:space:]]*}"}"
    [[ -z "${line}" || "${line}" == \#* ]] && continue
    line="${line#export }"
    [[ "${line}" == *=* ]] || continue
    key="${line%%=*}"
    key="${key%"${key##*[![:space:]]}"}"
    [[ "${key}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    val="${line#*=}"
    val="${val%"${val##*[![:space:]]}"}"
    if [[ "${val}" == \"*\" && "${val}" == *\" ]]; then
      val="${val:1:${#val}-2}"
    elif [[ "${val}" == \'*\' && "${val}" == *\' ]]; then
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

statguard_default_mode() {
  local repo_root="$1"
  if [[ -n "${STATGUARD_MODE:-}" ]]; then
    echo "${STATGUARD_MODE}"
  elif [[ -f "${repo_root}/.env.sandbox" && ( -n "${SANDBOX_HOST:-}" || -n "${SANDBOX_PORT:-}" || ! -f "${repo_root}/.env" ) ]]; then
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
  export STATGUARD_MODE="${mode}"

  if [[ "${mode}" == "cloud" ]]; then
    statguard_load_env_file_if_unset "${repo_root}/.env"
  else
    statguard_load_env_file_if_unset "${repo_root}/.env.sandbox"
    statguard_load_env_file_if_unset "${repo_root}/.env"
  fi

  local admin_url="${FLAGSMITH_ADMIN_API_URL:-}"
  if [[ -z "${admin_url}" ]]; then
    if [[ "${mode}" == "cloud" ]]; then
      admin_url="https://api.flagsmith.com"
    else
      admin_url="http://${SANDBOX_HOST:-127.0.0.1}:${SANDBOX_PORT:-8000}"
    fi
  fi
  admin_url="${admin_url%/}"
  admin_url="${admin_url%/api/v1}"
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
  local key="${explicit_key:-${FLAGSMITH_ENVIRONMENT_KEY:-${FLAGSMITH_CLIENT_KEY:-${VITE_FLAGSMITH_ENV_KEY:-${FLAGSMITH_ENVIRONMENT:-}}}}}"
  if [[ -z "${key}" && -n "${scoped_env}" ]]; then
    key="${!scoped_env:-}"
  fi
  if [[ -z "${key}" && -f "flagsmith.json" ]] && command -v jq >/dev/null 2>&1; then
    key="$(jq -r '.environment // .environment_key // empty' flagsmith.json 2>/dev/null || true)"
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

# Run Flagsmith CLI v2+ in an isolated subshell env:
# - Master API keys ({prefix}.{secret}) map to FLAGSMITH_API_KEY[_<host>_<port>].
# - Tokens without '.' (e.g., sandbox or OAuth) map to FLAGSMITH_ACCESS_TOKEN[_<host>_<port>].
statguard_exec_flagsmith() {
  local flagsmith_bin
  flagsmith_bin="$(statguard_flagsmith_bin)"
  local admin_url="${FLAGSMITH_ADMIN_API_URL}"
  local mode="${STATGUARD_MODE:-cloud}"

  local suffix="" scoped_api="" scoped_acc="" token=""
  if [[ "${admin_url}" != "https://api.flagsmith.com" ]]; then
    suffix="$(statguard_host_suffix "${admin_url}")"
    scoped_api="FLAGSMITH_API_KEY_${suffix}"
    scoped_acc="FLAGSMITH_ACCESS_TOKEN_${suffix}"
    token="${!scoped_api:-${!scoped_acc:-${FLAGSMITH_API_KEY:-${FLAGSMITH_ACCESS_TOKEN:-}}}}"
  else
    token="${FLAGSMITH_API_KEY:-${FLAGSMITH_ACCESS_TOKEN:-}}"
  fi

  if [[ -z "${token}" && "${mode}" == "sandbox" ]]; then
    token="fs_sandbox_admin_token"
  fi

  local resolved_env="${FLAGSMITH_ENVIRONMENT_KEY:-${FLAGSMITH_CLIENT_KEY:-${VITE_FLAGSMITH_ENV_KEY:-${FLAGSMITH_ENVIRONMENT:-}}}}"

  (
    while IFS='=' read -r k _; do
      if [[ "${k}" == FLAGSMITH_API_KEY* || "${k}" == FLAGSMITH_ACCESS_TOKEN* || "${k}" == FLAGSMITH_API_URL ]]; then
        unset "${k}"
      fi
    done < <(env)

    export FLAGSMITH_API_URL="${admin_url}"
    if [[ -n "${resolved_env}" ]]; then
      export FLAGSMITH_ENVIRONMENT="${resolved_env}"
    fi
    if [[ -n "${token}" ]]; then
      if [[ "${token}" == *.* && "${token}" != ser.* ]]; then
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
