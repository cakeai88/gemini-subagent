#!/usr/bin/env bash
set -euo pipefail

# gemini-subagent one-click installer (macOS Dual-Channel + Linux Cloud-Only)
# - Locates Python >= 3.11 across PATH, Homebrew, Framework, and pyenv
# - Creates .venv and installs gemini-subagent (editable, http2 extra optional)
# - Compiles native/macos/ax_helper.swift on macOS when swiftc is available
# - Installs gemini-subagent CLI (and optional agx-ego-login alias when Ego Lite is present)
# - Runs Chrome-first browser detection so new users get instant setup guidance

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${GEMINI_SUBAGENT_VENV_DIR:-${SCRIPT_DIR}/.venv}"
BIN_DIR="${GEMINI_SUBAGENT_BIN_DIR:-${HOME}/.local/bin}"
CONFIG_DIR="${GEMINI_SUBAGENT_CONFIG_DIR:-${HOME}/.config/gemini-subagent}"
# Use '-' (without colon) so GEMINI_SUBAGENT_EXTRAS="" explicitly opts out of extras
INSTALL_EXTRAS="${GEMINI_SUBAGENT_EXTRAS-http2}"

log() {
  printf '[gemini-subagent] %s\n' "$*"
}

warn() {
  printf '[gemini-subagent][WARN] %s\n' "$*" >&2
}

die() {
  printf '[gemini-subagent][ERROR] %s\n' "$*" >&2
  exit 1
}

check_py311() {
  local py="$1"
  [[ -z "${py}" ]] && return 1
  if [[ -x "${py}" ]] || command -v "${py}" >/dev/null 2>&1; then
    local resolved
    resolved="$(command -v "${py}" 2>/dev/null || printf '%s' "${py}")"
    if "${resolved}" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      printf '%s\n' "${resolved}"
      return 0
    fi
  fi
  return 1
}

find_python() {
  local candidate found
  for candidate in \
    "${GEMINI_SUBAGENT_PYTHON:-}" \
    python3.13 python3.12 python3.11 python3 \
    /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 /opt/homebrew/bin/python3 \
    /usr/local/bin/python3.13 /usr/local/bin/python3.12 /usr/local/bin/python3.11 \
    /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.11/bin/python3 \
    "${HOME}/.pyenv/shims/python3"; do
    if found="$(check_py311 "${candidate}")"; then
      printf '%s\n' "${found}"
      return 0
    fi
  done
  return 1
}

setup_python_env() {
  local py_bin
  if ! py_bin="$(find_python)"; then
    if [[ "$(uname -s)" == "Darwin" ]]; then
      die "Python >= 3.11 is required (macOS ships Python 3.9 by default). Install via 'brew install python@3.12' or 'https://www.python.org/downloads/' and re-run."
    else
      die "Python >= 3.11 is required. Install Python 3.11+ (e.g. 'sudo apt install python3.12 python3.12-venv' or 'uv') and re-run."
    fi
  fi
  log "Using Python: ${py_bin}"

  if [[ ! -d "${VENV_DIR}" ]]; then
    log "Creating virtual environment at ${VENV_DIR}"
    "${py_bin}" -m venv "${VENV_DIR}"
  else
    log "Reusing existing virtual environment at ${VENV_DIR}"
  fi

  local venv_pip="${VENV_DIR}/bin/pip"
  local target_spec="${SCRIPT_DIR}"
  if [[ -n "${INSTALL_EXTRAS}" ]]; then
    target_spec="${SCRIPT_DIR}[${INSTALL_EXTRAS}]"
  fi

  log "Installing gemini-subagent (${target_spec})"
  if command -v uv >/dev/null 2>&1 && [[ -z "${GEMINI_SUBAGENT_DISABLE_UV:-}" ]]; then
    if uv pip install --python "${VENV_DIR}/bin/python" --editable "${target_spec}"; then
      return 0
    fi
    warn "uv editable install failed; falling back to venv pip."
  fi

  if ! "${venv_pip}" install --editable "${target_spec}"; then
    warn "Editable install with extras failed; retrying core editable install without build isolation."
    "${venv_pip}" install --no-build-isolation --no-deps --editable "${SCRIPT_DIR}" \
      || die "Failed to install gemini-subagent into ${VENV_DIR}."
  fi
}

build_macos_ax_helper() {
  if [[ "$(uname -s)" != "Darwin" ]]; then
    log "Non-macOS host detected ($(uname -s)); skipping Swift AX helper (Cloud-only mode ready)."
    return 0
  fi

  if [[ "${GEMINI_SUBAGENT_SKIP_SWIFT:-0}" == "1" ]]; then
    log "GEMINI_SUBAGENT_SKIP_SWIFT=1 set; skipping Swift AX helper compilation."
    return 0
  fi

  local swift_src="${SCRIPT_DIR}/native/macos/ax_helper.swift"
  local swift_out="${SCRIPT_DIR}/native/macos/gemini-ax-helper"

  if [[ ! -f "${swift_src}" ]]; then
    warn "Swift source not found at ${swift_src}; skipping native AX helper build."
    return 0
  fi

  if ! command -v swiftc >/dev/null 2>&1; then
    warn "swiftc not found. Cloud channel is ready; run 'xcode-select --install' then re-run install.sh to enable the macOS Desktop channel."
    return 0
  fi

  log "Compiling native macOS AX helper with swiftc -O"
  swiftc -O "${swift_src}" -o "${swift_out}"
  chmod 755 "${swift_out}"
  log "Built ${swift_out}"
}

detect_ego_lite_installed() {
  [[ -d "/Applications/Ego Lite.app" ]] \
    || [[ -d "${HOME}/Applications/Ego Lite.app" ]] \
    || command -v ego-browser >/dev/null 2>&1 \
    || [[ -x "${HOME}/.local/bin/ego-browser" ]]
}

install_cli_shims() {
  mkdir -p "${BIN_DIR}"

  local subagent_bin="${VENV_DIR}/bin/gemini-subagent"
  if [[ -x "${subagent_bin}" ]]; then
    ln -sf "${subagent_bin}" "${BIN_DIR}/gemini-subagent"
    log "Installed command: ${BIN_DIR}/gemini-subagent"
  else
    cat > "${BIN_DIR}/gemini-subagent" <<EOF
#!/usr/bin/env bash
exec "${VENV_DIR}/bin/python" -m gemini_subagent.router.cli "\$@"
EOF
    chmod 755 "${BIN_DIR}/gemini-subagent"
    log "Installed wrapper command: ${BIN_DIR}/gemini-subagent"
  fi

  local swift_out="${SCRIPT_DIR}/native/macos/gemini-ax-helper"
  if [[ -x "${swift_out}" ]]; then
    ln -sf "${swift_out}" "${BIN_DIR}/gemini-ax-helper"
    log "Linked helper binary: ${BIN_DIR}/gemini-ax-helper"
  fi

  if detect_ego_lite_installed || [[ "${GEMINI_SUBAGENT_INSTALL_EGO_SHIM:-0}" == "1" ]]; then
    local ego_target="${BIN_DIR}/agx-ego-login"
    cat > "${ego_target}" <<EOF
#!/usr/bin/env bash
exec "${BIN_DIR}/gemini-subagent" login --browser ego "\$@"
EOF
    chmod 755 "${ego_target}"
    log "Ego Lite detected; installed compatibility alias: ${ego_target}"
  fi
}

prepare_config_dir() {
  mkdir -p "${CONFIG_DIR}"
  chmod 700 "${CONFIG_DIR}"
  if [[ -f "${CONFIG_DIR}/cookie.txt" ]]; then
    chmod 600 "${CONFIG_DIR}/cookie.txt"
  fi
}

print_browser_summary() {
  log "Checking browser environment (Chrome default, Ego Lite recommended)..."
  "${BIN_DIR}/gemini-subagent" login --detect-only || true
}

main() {
  setup_python_env
  build_macos_ax_helper
  install_cli_shims
  prepare_config_dir
  print_browser_summary

  log "Installation complete."
  case ":${PATH}:" in
    *":${BIN_DIR}:"*) ;;
    *)
      warn "${BIN_DIR} is not in your PATH. Add the following to your shell profile:"
      printf '  export PATH="%s:$PATH"\n' "${BIN_DIR}"
      ;;
  esac
  log "Next steps:"
  log "  1) Run 'gemini-subagent login' (auto-connects Google Chrome / Chromium or Ego Lite; or use '--clipboard')"
  log "  2) Run 'gemini-subagent doctor' to verify channel health."
}

main "$@"
