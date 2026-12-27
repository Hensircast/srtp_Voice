from __future__ import annotations

import glob
import importlib
import os
import platform
import re
import shutil
import sys
from ctypes.util import find_library
from pathlib import Path
from typing import Any

from .config import AppConfig
from .piper_session import resolve_piper_executable
from .ser import SenseVoiceSERBackend
from .serial_out import linux_serial_devices, serial_permission_hint, serial_permissions


def _error_context(exc: Exception, limit: int = 240) -> str:
    message = " ".join(str(exc).split())
    if len(message) > limit:
        message = message[: limit - 3] + "..."
    return f"{type(exc).__name__}: {message or '<no message>'}"


def _warning_device(error: str, index: object = None) -> dict[str, Any]:
    return {
        "status": "warning",
        "index": index,
        "name": None,
        "channels": None,
        "sample_rate": None,
        "error": error,
    }


def _collect_device(sounddevice: Any, index: object, kind: str) -> dict[str, Any]:
    try:
        normalized_index = int(index) if index is not None else None
    except (TypeError, ValueError):
        normalized_index = index

    if normalized_index is None or (
        isinstance(normalized_index, int) and normalized_index < 0
    ):
        return _warning_device(f"No default {kind} audio device", normalized_index)

    try:
        info = sounddevice.query_devices(normalized_index, kind=kind)
    except Exception as exc:
        return _warning_device(_error_context(exc), normalized_index)

    channel_key = "max_input_channels" if kind == "input" else "max_output_channels"
    return {
        "status": "ok",
        "index": normalized_index,
        "name": info.get("name", "unknown"),
        "channels": info.get(channel_key),
        "sample_rate": info.get("default_samplerate"),
        "error": None,
    }


def _collect_audio_environment() -> dict[str, Any]:
    audio: dict[str, Any] = {}

    def probe(name):
        try:
            module = importlib.import_module(name)
        except Exception as exc:
            audio[name] = {
                "status": "warning", "available": False, "version": None, "error": _error_context(exc),
            }
            return None
        audio[name] = {
            "status": "ok", "available": True,
            "version": getattr(module, "__version__", "unknown"), "error": None,
        }
        return module

    probe("soundfile")
    sounddevice = probe("sounddevice")
    if sounddevice is None:
        context = f"sounddevice unavailable: {audio['sounddevice']['error']}"
        audio["portaudio"] = {"status": "warning", "version": None, "text": None, "error": context}
        audio["default_input"] = _warning_device(context)
        audio["default_output"] = _warning_device(context)
        return audio
    try:
        portaudio_version = sounddevice.get_portaudio_version()
        if isinstance(portaudio_version, tuple):
            version = portaudio_version[0] if portaudio_version else None
            version_text = portaudio_version[1] if len(portaudio_version) > 1 else None
        else:
            version = portaudio_version
            version_text = str(portaudio_version)
        audio["portaudio"] = {
            "status": "ok",
            "version": version,
            "text": version_text,
            "error": None,
        }
    except Exception as exc:
        audio["portaudio"] = {
            "status": "warning",
            "version": None,
            "text": None,
            "error": _error_context(exc),
        }

    try:
        default_devices = sounddevice.default.device
        input_index = default_devices[0]
        output_index = default_devices[1]
    except Exception as exc:
        context = _error_context(exc)
        audio["default_input"] = _warning_device(context)
        audio["default_output"] = _warning_device(context)
    else:
        audio["default_input"] = _collect_device(sounddevice, input_index, "input")
        audio["default_output"] = _collect_device(sounddevice, output_index, "output")

    return audio


def _ser_model_path(cfg: AppConfig) -> Path | None:
    if cfg.ser_model:
        return Path(cfg.ser_model)
    if cfg.ser_backend.strip().lower() == "sensevoice":
        return SenseVoiceSERBackend.DEFAULT_MODEL_PATH
    return None


def _path_diagnostic(path: Path | None, *, probe: bool = True) -> dict[str, Any]:
    if path is None:
        return {"path": None, "exists": False, "probed": False}
    if not probe:
        # Callers that must not touch a network namespace read the resolved
        # path only; no exists()/stat() is issued here.
        return {"path": str(path), "exists": None, "probed": False}
    return {"path": str(path), "exists": path.exists(), "probed": True}


def _read_linux_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def _linux_groups() -> dict[str, bool]:
    groups = dict.fromkeys(("audio", "dialout", "uucp"), False)
    try:
        import grp

        gids = {*os.getgroups(), os.getegid()}
    except (ImportError, AttributeError, OSError):
        return groups
    for name in groups:
        try:
            groups[name] = grp.getgrnam(name).gr_gid in gids
        except (KeyError, OSError):
            pass
    return groups


def _library_found(name: str) -> bool:
    try:
        return bool(find_library(name))
    except (OSError, ValueError):
        return False


def _linux_diagnostics(piper: Path, *, probe_paths: bool) -> dict[str, Any]:
    if platform.system() != "Linux":
        return {"applicable": False}
    distro = {}
    for line in _read_linux_text("/etc/os-release").splitlines():
        key, _, value = line.partition("=")
        value = value.strip().strip("'\"")
        if key in {"ID", "VERSION_ID"} and re.fullmatch(r"[a-zA-Z0-9._-]{1,40}", value):
            distro[key] = value
    runtime = os.getenv("XDG_RUNTIME_DIR")
    cards = _read_linux_text("/proc/asound/cards")
    audio = {
        "pipewire": bool(shutil.which("pw-cli") or
                         (runtime and os.path.exists(os.path.join(runtime, "pipewire-0")))),
        "pulseaudio": bool(os.getenv("PULSE_SERVER") or shutil.which("pactl")),
        "alsa_cards": len(re.findall(r"(?m)^[ \t]*[0-9]+[ \t]+\[", cards)),
        "xdg_runtime_dir_set": bool(runtime),
    }
    libraries = {
        "portaudio": _library_found("portaudio"),
        "sndfile": _library_found("sndfile"),
        "espeak_ng": bool(shutil.which("espeak-ng") or
                          os.path.isdir("/usr/share/espeak-ng-data") or
                          glob.glob("/usr/lib/*/espeak-ng-data")),
    }
    return {
        "applicable": True,
        "arch": platform.machine(),
        "distro": distro,
        "audio_stack": audio,
        "shared_libraries": libraries,
        "groups": _linux_groups(),
        "serial_ports": [serial_permissions(dev) for dev in linux_serial_devices()],
        "piper_executable_x_ok": os.access(piper, os.X_OK) if probe_paths and piper.is_file() else None,
    }


def collect_diagnostics(cfg: AppConfig, *, probe_paths: bool = True) -> dict[str, Any]:
    """Collect read-only platform, backend, path, and audio diagnostics.

    ``probe_paths=False`` keeps the same shape but reports ``exists=None`` and
    ``probed=False`` for every model path, so a caller can inspect paths itself
    (for example to skip UNC/network namespaces). The default keeps the
    historical behaviour, including the resolved SenseVoice default path.
    """

    ffmpeg = shutil.which("ffmpeg")
    piper = Path(cfg.tts_piper_exe)
    if probe_paths:
        try:
            piper = resolve_piper_executable(cfg)
        except OSError:
            pass  # Keep the configured location to report a missing executable.
    return {
        "linux": _linux_diagnostics(piper, probe_paths=probe_paths),
        "system": {
            "os": platform.system(),
            "platform": platform.platform(),
            "python": sys.version.split()[0],
        },
        "config": {
            "sample_rate": cfg.sample_rate,
            "vad_backend": cfg.vad_backend,
            "asr_backend": cfg.asr_backend,
            "asr_model": cfg.asr_model,
            "ser_backend": cfg.ser_backend,
            "llm_backend": cfg.llm_backend,
            "llm_model": cfg.llm_model,
            "tts_backend": cfg.tts_backend,
        },
        "paths": {
            "ser_model": _path_diagnostic(_ser_model_path(cfg), probe=probe_paths),
            "piper_executable": _path_diagnostic(piper, probe=probe_paths),
            "piper_model": _path_diagnostic(Path(cfg.tts_piper_model), probe=probe_paths),
        },
        "ffmpeg": {
            "status": "ok" if ffmpeg else "warning",
            "path": ffmpeg,
        },
        "audio": _collect_audio_environment(),
    }


def safe_version(value: Any) -> str | int | None:
    if type(value) is int or (isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", value)):
        return value
    return None


def _print_dependency(label: str, data: dict[str, Any]) -> None:
    status = data["status"].upper()
    if data["status"] == "ok":
        print(f"[{status}] {label}: version={safe_version(data.get('version'))}")
    else:
        print(f"[{status}] {label}: unavailable")


def _print_device(label: str, data: dict[str, Any]) -> None:
    status = data["status"].upper()
    if data["status"] == "ok":
        print(
            f"[{status}] {label}: index={safe_version(data['index'])}, "
            f"channels={data['channels']}, sample_rate={data['sample_rate']}"
        )
    else:
        print(f"[{status}] {label}: unavailable. Check --list-audio-devices.")


def _print_linux(linux: dict[str, Any], ffmpeg_ok: bool) -> None:
    distro, stack = linux["distro"], linux["audio_stack"]
    libraries, groups = linux["shared_libraries"], linux["groups"]
    print(f"[INFO] Linux: {distro.get('ID', '?')} {distro.get('VERSION_ID', '?')} {linux['arch']}")
    print(f"[INFO] PipeWire={stack['pipewire']} PulseAudio={stack['pulseaudio']} "
          f"ALSA cards={stack['alsa_cards']} XDG_RUNTIME_DIR set={stack['xdg_runtime_dir_set']}")
    print(f"[INFO] PortAudio={libraries['portaudio']} libsndfile={libraries['sndfile']} "
          f"espeak-ng={libraries['espeak_ng']} Piper executable={linux['piper_executable_x_ok']}")
    print(f"[INFO] Groups: audio={groups['audio']} dialout={groups['dialout']} uucp={groups['uucp']}")
    print(f"[INFO] Serial ports: {len(linux['serial_ports'])}")
    for port in linux["serial_ports"]:
        print(f"  {port['device']} read={port['readable']} write={port['writable']}")
    if not stack["xdg_runtime_dir_set"]:
        print("[HINT] For headless SSH, check the logged-in user's audio session and XDG_RUNTIME_DIR.")
    if not (libraries["portaudio"] and libraries["sndfile"] and ffmpeg_ok):
        print("[HINT] Debian/Ubuntu: sudo apt install portaudio19-dev libsndfile1 ffmpeg")
    if not libraries["espeak_ng"]:
        print("[HINT] Check bundled espeak-ng-data or install espeak-ng if required by Piper.")
    if linux["piper_executable_x_ok"] is False:
        print("[HINT] Check TTS_PIPER_EXE and grant execute permission: chmod +x <piper-binary>")
    hint = serial_permission_hint(linux["serial_ports"])
    if hint:
        print(f"[HINT] {hint}")
    if hint or not groups["audio"]:
        print("[HINT] If device access is denied on Debian/Ubuntu: sudo usermod -aG dialout,audio $USER")


def print_diagnostics(data: dict[str, Any]) -> None:
    """Print collected diagnostics without exposing environment secrets."""
    system = data["system"]
    config = data["config"]
    paths = data["paths"]
    audio = data["audio"]

    print("=== SRTP Voice Diagnostics ===")
    print(f"[INFO] OS: {system['os']}")
    print(f"[INFO] Python: {system['python']}")
    print(f"[INFO] Sample rate: {config['sample_rate']} Hz")
    # The internal path records are also used by doctor. Print only facts,
    # never configured paths, arbitrary model IDs, device names or exception text.
    known = {"energy", "mock", "faster_whisper", "heuristic", "sensevoice",
             "ollama", "lmstudio", "piper", "edge_tts"}
    for component in ("vad", "asr", "ser", "llm", "tts"):
        backend = config[f"{component}_backend"]
        print(f"[INFO] {component.upper()}: {backend if backend in known else '<custom>'}")
    for label, key in (("SER model", "ser_model"), ("Piper executable", "piper_executable"),
                       ("Piper model", "piper_model")):
        print(f"[INFO] {label}: exists={paths[key]['exists']}")
    ffmpeg = data["ffmpeg"]
    print(f"[{ffmpeg['status'].upper()}] FFmpeg: {'found' if ffmpeg['path'] else 'not found'}")
    _print_dependency("sounddevice", audio["sounddevice"])
    _print_dependency("soundfile", audio["soundfile"])

    _print_dependency("PortAudio", audio["portaudio"])

    _print_device("Default input device", audio["default_input"])
    _print_device("Default output device", audio["default_output"])
    if data.get("linux", {}).get("applicable"):
        _print_linux(data["linux"], bool(ffmpeg["path"]))
