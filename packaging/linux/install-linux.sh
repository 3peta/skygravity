#!/usr/bin/env bash
set -euo pipefail

echo "Installing SkyGravity on Linux..."
INSTALL_DIR="${HOME}/.skygravity"
mkdir -p "${INSTALL_DIR}"

if [ ! -d "${INSTALL_DIR}/venv" ]; then
    # Use --system-site-packages so distro PyGObject (gi / AT-SPI2) is visible inside the venv
    python3 -m venv --system-site-packages "${INSTALL_DIR}/venv"
fi

"${INSTALL_DIR}/venv/bin/pip" install --upgrade pip
if [ -f "pyproject.toml" ]; then
    if ! "${INSTALL_DIR}/venv/bin/pip" install -e ".[live]"; then
        echo "Warning: optional live audio extras failed to install; falling back to base package."
        echo "Tip: install PortAudio (e.g. 'sudo apt install libportaudio2' or 'sudo pacman -S portaudio')."
        "${INSTALL_DIR}/venv/bin/pip" install -e .
    fi
fi

mkdir -p "${HOME}/.local/bin"
ln -sf "${INSTALL_DIR}/venv/bin/skygravity" "${HOME}/.local/bin/skygravity"

echo "Running skygravity doctor..."
"${INSTALL_DIR}/venv/bin/python3" -m skygravity.cli doctor --json || true
echo "Tip: ensure ${HOME}/.local/bin (or ${INSTALL_DIR}/venv/bin) is on your PATH to run 'skygravity' directly."
echo "SkyGravity Linux installation complete."
