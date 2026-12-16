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
fi

echo "Running skygravity doctor..."
"${INSTALL_DIR}/venv/bin/python3" -m skygravity.cli doctor --json || true
echo "SkyGravity macOS installation complete."
