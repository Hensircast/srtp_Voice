#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
usage() {
    cat <<'HELP'
Usage: bash scripts/linux/setup.sh [--with-asr] [--with-ser] [--check-only] [--install-sys-deps]
  --check-only        Inspect the host and run diagnostics without writing files or installing packages
  --install-sys-deps  Ask apt to install Debian/Ubuntu system dependencies before setup
  --with-asr          Include requirements-asr.txt
  --with-ser          Include requirements-ser.txt
  --help              Show this help
Use PYTHON_BIN to select Python 3.11+. For offline pip, set PIP_NO_INDEX=1 and PIP_FIND_LINKS to a wheelhouse.
This script does not install models or change group membership.
HELP
}

check_only=0
install_sys=0
requirements=(-r requirements.txt)
for arg in "$@"; do
    case "$arg" in
        --help|-h) usage; exit 0 ;;
        --check-only) check_only=1 ;;
        --install-sys-deps) install_sys=1 ;;
        --with-asr) requirements+=(-r requirements-asr.txt) ;;
        --with-ser) requirements+=(-r requirements-ser.txt) ;;
        *) usage >&2; exit 2 ;;
    esac
done
if (( check_only && install_sys )); then
    echo "--check-only and --install-sys-deps cannot be combined." >&2
    exit 2
fi

if (( install_sys )); then
    sudo apt install python3 python3-venv portaudio19-dev libsndfile1 ffmpeg
fi
export PYTHONDONTWRITEBYTECODE=1
PYTHON_BIN=${PYTHON_BIN:-python3}
if [[ -x .venv/bin/python ]]; then
    PYTHON_BIN=.venv/bin/python
elif (( check_only )) && [[ -x venv/bin/python ]]; then
    PYTHON_BIN=venv/bin/python
fi
if ! "$PYTHON_BIN" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo "Python 3.11+ is required. Check PYTHON_BIN and the existing .venv." >&2
    exit 1
fi

missing=()
for lib in portaudio sndfile; do
    if ! "$PYTHON_BIN" -c 'import ctypes.util, sys; sys.exit(not ctypes.util.find_library(sys.argv[1]))' "$lib"; then
        if [[ $lib == portaudio ]]; then missing+=(portaudio19-dev); else missing+=(libsndfile1); fi
    fi
done
command -v ffmpeg >/dev/null || missing+=(ffmpeg)
if (( ${#missing[@]} )); then
    echo "Missing system dependencies. On Debian/Ubuntu run: sudo apt install ${missing[*]}" >&2
fi

if (( !check_only )); then
    if [[ ! -x .venv/bin/python ]]; then
        "$PYTHON_BIN" -m venv .venv || {
            echo "Check venv support. On Debian/Ubuntu run: sudo apt install python3-venv" >&2
            exit 1
        }
    fi
    PYTHON_BIN=.venv/bin/python
    "$PYTHON_BIN" -m pip install "${requirements[@]}"
    if [[ ! -e .env && ! -L .env ]]; then
        cp -n .env.example .env
    fi
fi

if [[ -f tools/piper/piper ]]; then
    if [[ ! -x tools/piper/piper ]]; then
        echo "Bundled Piper lacks execute permission. Check the binary before running chmod +x tools/piper/piper." >&2
    fi
elif ! command -v piper >/dev/null && [[ ! -x ${HOME:-}/.local/bin/piper ]]; then
    echo "Optional Piper not found. Check TTS_PIPER_EXE if using the Piper backend." >&2
fi
groups=" $(id -nG) "
if [[ $groups != *" audio "* || $groups != *" dialout "* ]]; then
    echo 'If ALSA or serial access is denied, check ACLs or run sudo usermod -aG dialout,audio $USER and log in again.' >&2
fi
"$PYTHON_BIN" main.py --diagnose
