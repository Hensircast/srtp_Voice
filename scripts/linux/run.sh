#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
PYTHON_BIN=python3
for python in .venv/bin/python venv/bin/python; do
    if [[ -x "$python" ]]; then
        PYTHON_BIN="$python"
        break
    fi
done

if [[ -z ${XDG_RUNTIME_DIR:-} && -z ${PULSE_SERVER:-} ]]; then
    echo "Headless session: check PipeWire/PulseAudio access or select an ALSA device with --list-audio-devices." >&2
fi
exec "$PYTHON_BIN" main.py "$@"
