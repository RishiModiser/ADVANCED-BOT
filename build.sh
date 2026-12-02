#!/bin/bash
# ========================================================
# HumanexBot Version 5.0 - Build Script (Linux/macOS)
# ========================================================
# Builds a single executable from humanexbot_v5.py
# Usage: chmod +x build.sh && ./build.sh
# ========================================================

set -e

# Always run from the script's own directory, wherever it is invoked from.
cd "$(dirname "$0")"

echo ""
echo "========================================================"
echo "|      HUMANEX BOT v5.0 - Build Script                          |"
echo "========================================================"
echo ""

# ── Find Python ────────────────────────────────────────────────────────────
PYTHON_CMD=""
if command -v python3 &> /dev/null; then
    PYTHON_CMD="python3"
elif command -v python &> /dev/null; then
    PYTHON_CMD="python"
fi

if [ -z "$PYTHON_CMD" ]; then
    echo "ERROR: Python is not installed!"
    echo "Please install Python 3.8+ from https://www.python.org/downloads/"
    exit 1
fi

echo "[1/3] Python found: $($PYTHON_CMD --version)"
echo ""

# ── Build virtualenv ───────────────────────────────────────────────────────
# Install into a dedicated .build-venv (like build.bat does) instead of the
# system Python: PEP 668 systems (Debian/Ubuntu 23.04+, Fedora) refuse
# pip installs into the system interpreter ("externally-managed-environment").
if [ ! -x ".build-venv/bin/python" ]; then
    echo "Creating build virtualenv (.build-venv)..."
    "$PYTHON_CMD" -m venv .build-venv
fi
VENV_PYTHON=".build-venv/bin/python"

# ── Install build dependencies ─────────────────────────────────────────────
echo "[2/3] Installing dependencies..."
"$VENV_PYTHON" -m pip install --upgrade pip
"$VENV_PYTHON" -m pip install pyinstaller==6.11.1
"$VENV_PYTHON" -m pip install -r requirements.txt
echo ""

# ── Build executable ───────────────────────────────────────────────────────
echo "[3/3] Building executable..."
echo "      This may take several minutes..."
echo ""
rm -rf build dist
export PLAYWRIGHT_BROWSERS_PATH="$PWD/playwright-browsers"
"$VENV_PYTHON" -m playwright install chromium firefox
"$VENV_PYTHON" -m PyInstaller --clean --noconfirm humanexbot_v5.spec

if [ -f "dist/HumanexBot" ]; then
    chmod +x "dist/HumanexBot"
    echo ""
    echo "========================================================"
    echo "|      BUILD SUCCESSFUL!                              |"
    echo "|                                                      |"
    echo "|      Executable: dist/HumanexBot                    |"
    echo "========================================================"
    echo ""
else
    echo ""
    echo "BUILD FAILED - Executable not found."
    exit 1
fi
