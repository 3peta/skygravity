#!/usr/bin/env bash
set -euo pipefail

echo "Installing SkyGravity on macOS..."
INSTALL_DIR="${HOME}/.skygravity"
mkdir -p "${INSTALL_DIR}"

if [ ! -d "${INSTALL_DIR}/venv" ]; then
    python3 -m venv "${INSTALL_DIR}/venv"
fi

"${INSTALL_DIR}/venv/bin/pip" install --upgrade pip
if [ -f "pyproject.toml" ]; then
    "${INSTALL_DIR}/venv/bin/pip" install -e .
    if ! "${INSTALL_DIR}/venv/bin/pip" install -e ".[macos]"; then
        echo "Warning: optional macOS PyObjC extras failed to install; falling back to JXA."
    fi
    if ! "${INSTALL_DIR}/venv/bin/pip" install -e ".[live]"; then
        echo "Warning: optional live audio extras failed to install; voice audio I/O may need PortAudio."
        echo "Tip: if sounddevice needs PortAudio, run: brew install portaudio"
    fi
fi

echo "Running skygravity doctor..."
"${INSTALL_DIR}/venv/bin/python3" -m skygravity.cli doctor --json || true
echo "Tip: add ${INSTALL_DIR}/venv/bin to your PATH to run 'skygravity' directly."
echo "SkyGravity macOS installation complete."
