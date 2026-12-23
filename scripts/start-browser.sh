#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${XOP_APP_DIR:-/root/x-operator}"
DISPLAY_NUM="${XOP_DISPLAY:-:99}"
CDP_PORT="${XOP_CDP_PORT:-46360}"
PROFILE_DIR="${XOP_PROFILE_DIR:-${APP_DIR}/data/chrome-profile}"
PROXY_URL="${XOP_PROXY_URL:-http://127.0.0.1:20172}"
CHROME_BIN="${XOP_CHROME_BIN:-/root/.cache/ms-playwright/chromium-1228/chrome-linux64/chrome}"

if [[ ! -x "${CHROME_BIN}" ]]; then
  echo "ERROR: Chrome binary not found or not executable: ${CHROME_BIN}" >&2
  exit 1
fi

mkdir -p "${PROFILE_DIR}"

# Clean up stale Xvfb lock for this display if no process owns it
DISP_IDX="${DISPLAY_NUM#:}"
if [[ -e "/tmp/.X${DISP_IDX}-lock" ]]; then
  OLD_PID="$(cat "/tmp/.X${DISP_IDX}-lock" 2>/dev/null | tr -d '[:space:]' || true)"
  if [[ -z "${OLD_PID}" ]] || ! kill -0 "${OLD_PID}" 2>/dev/null; then
    rm -f "/tmp/.X${DISP_IDX}-lock" "/tmp/.X11-unix/X${DISP_IDX}" || true
  fi
fi

Xvfb "${DISPLAY_NUM}" -screen 0 1920x1080x24 -nolisten tcp &
XVFB_PID=$!

cleanup() {
  if kill -0 "${XVFB_PID}" 2>/dev/null; then
    kill "${XVFB_PID}" 2>/dev/null || true
    wait "${XVFB_PID}" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

for _ in $(seq 1 20); do
  if [[ -S "/tmp/.X11-unix/X${DISP_IDX}" ]]; then
    break
  fi
  sleep 0.25
done

export DISPLAY="${DISPLAY_NUM}"

CHROME_ARGS=(
  --remote-debugging-port="${CDP_PORT}"
  --remote-debugging-address=127.0.0.1
  --user-data-dir="${PROFILE_DIR}"
  --window-size=1920,1080
  --no-first-run
  --no-default-browser-check
  --disable-dev-shm-usage
  --disable-gpu
  --disable-software-rasterizer
  --lang=zh-CN
)

if [[ -n "${PROXY_URL}" ]]; then
  CHROME_ARGS+=(--proxy-server="${PROXY_URL}" --proxy-bypass-list="localhost;127.0.0.1")
fi

# Chromium requires --no-sandbox when running as root on a Linux VPS
if [[ "$(id -u)" -eq 0 ]]; then
  CHROME_ARGS+=(--no-sandbox)
fi

"${CHROME_BIN}" "${CHROME_ARGS[@]}" about:blank
