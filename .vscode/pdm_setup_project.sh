#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_DIR"

if ! command -v pdm >/dev/null 2>&1; then
    echo "PDM not found. Install it from https://pdm-project.org/ and add it to PATH." >&2
    exit 1
fi

echo "Initializing Git submodules..."
git submodule update --init --recursive

echo "Installing project and development dependencies..."
pdm install --group dev --frozen-lockfile

echo "Vendoring QtPy dependencies into the plugin..."
pdm run python dev.py vendor

echo "Building the Blendkit Client..."
pdm run python dev.py client

echo "Setup complete. Select the .venv interpreter in VS Code."
