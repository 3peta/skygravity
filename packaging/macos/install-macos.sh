#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
if [[ ! -f "${REPO_ROOT}/pyproject.toml" ]]; then
    echo "SkyGravity source checkout not found: ${REPO_ROOT}" >&2
    exit 1
fi
cd -- "${REPO_ROOT}"

echo "Installing SkyGravity on macOS..."
INSTALL_DIR="${HOME}/.skygravity"
mkdir -p "${INSTALL_DIR}"

if [ ! -d "${INSTALL_DIR}/venv" ]; then
    python3 -m venv "${INSTALL_DIR}/venv"
fi

"${INSTALL_DIR}/venv/bin/pip" install --upgrade pip
"${INSTALL_DIR}/venv/bin/pip" install -e .
if ! "${INSTALL_DIR}/venv/bin/pip" install -e ".[macos]"; then
    echo "Warning: optional macOS PyObjC extras failed to install; falling back to JXA."
fi
if ! "${INSTALL_DIR}/venv/bin/pip" install -e ".[live]"; then
    echo "Warning: optional live audio extras failed to install; voice audio I/O may need PortAudio."
    echo "Tip: if sounddevice needs PortAudio, run: brew install portaudio"
fi

mkdir -p "${HOME}/.local/bin"
ln -sf "${INSTALL_DIR}/venv/bin/skygravity" "${HOME}/.local/bin/skygravity"

echo "Running skygravity doctor..."
"${INSTALL_DIR}/venv/bin/python3" -m skygravity.cli doctor --json || true
echo "Tip: ensure ${HOME}/.local/bin (or ${INSTALL_DIR}/venv/bin) is on your PATH to run 'skygravity' directly."
echo "SkyGravity macOS installation complete."
