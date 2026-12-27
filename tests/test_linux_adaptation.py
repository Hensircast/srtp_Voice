"""Dual-platform offline tests for V2.0.0 Linux advanced adaptation.

Exercises audio device selection, ALSA/USB sample-rate resampling, POSIX
SIGTERM/SIGHUP graceful shutdown, Piper POSIX session/PATH discovery, Linux
platform diagnostics/doctor sanitization, cross-platform LLM hints, packaging
metadata, and Linux deployment scripts on both Windows and Ubuntu CI.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import tomllib
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import main as app_main
from srtp_voice import audio_io, config as config_module, diagnostics, llm, piper_session, serial_out
from srtp_voice.config import AppConfig, parse_audio_device
from srtp_voice.streaming import AudioChunk, TextChunk
from srtp_voice.streaming_asr import MicrophoneFrameStream
from srtp_voice.streaming_tts import CancellableWavPlayer, IncrementalTTSPlayer
from tools import workbench_doctor

PROJECT_ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- #
# A. Audio device selection, listing, and hardware sample-rate resampling
# --------------------------------------------------------------------------- #
def test_parse_audio_device_and_env_config(monkeypatch) -> None:
    assert parse_audio_device(None) is None
    assert parse_audio_device("   ") is None
    assert parse_audio_device("0") == 0
    assert parse_audio_device(" 12 ") == 12
    assert parse_audio_device("USB Audio") == "USB Audio"

    monkeypatch.setattr(config_module, "load_dotenv", None)
    monkeypatch.setenv("AUDIO_INPUT_DEVICE", "3")
    monkeypatch.setenv("AUDIO_OUTPUT_DEVICE", "hw:1,0")
    monkeypatch.setenv("AUDIO_INPUT_SAMPLE_RATE", "auto")
    cfg = AppConfig.from_env()
    assert cfg.audio_input_device == 3
    assert cfg.audio_output_device == "hw:1,0"
    assert cfg.audio_input_sample_rate == "auto"

    monkeypatch.setenv("AUDIO_INPUT_SAMPLE_RATE", "48000")
    assert AppConfig.from_env().audio_input_sample_rate == 48000

    monkeypatch.setenv("AUDIO_INPUT_SAMPLE_RATE", "0")
    with pytest.raises(ValueError, match="AUDIO_INPUT_SAMPLE_RATE"):
        AppConfig.from_env()

    monkeypatch.setenv("AUDIO_INPUT_SAMPLE_RATE", "fast")
    with pytest.raises(ValueError, match="AUDIO_INPUT_SAMPLE_RATE"):
        AppConfig.from_env()


def test_device_options_omits_kwarg_when_unset() -> None:
    assert audio_io.device_options(None) == {}
    assert audio_io.device_options(0) == {"device": 0}
    assert audio_io.device_options("USB") == {"device": "USB"}


def test_list_audio_devices_cli_exits_before_outputs_and_handles_empty(
    monkeypatch, tmp_path, capsys
) -> None:
    fake_sd = SimpleNamespace(
        query_devices=lambda: [
            {
                "name": "USB Mic",
                "hostapi": 0,
                "max_input_channels": 1,
                "max_output_channels": 0,
                "default_samplerate": 48000.0,
            },
            {
                "name": "Headphones",
                "hostapi": 99,  # out-of-range hostapi handled safely
                "max_input_channels": 0,
                "max_output_channels": 2,
                "default_samplerate": 44100.0,
            },
        ],
        query_hostapis=lambda: [{"name": "ALSA"}],
        default=SimpleNamespace(device=(0, 1)),
    )
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)
    monkeypatch.setattr(sys, "argv", ["main.py", "--list-audio-devices"])
    out_dir = tmp_path / "never-created"
    monkeypatch.setenv("OUTPUT_DIR", str(out_dir))

    app_main.main()
    captured = capsys.readouterr().out
    assert "USB Mic" in captured
    assert "ALSA" in captured
    assert "48000 Hz" in captured
    assert "input" in captured
    assert "Headphones" in captured
    assert "unknown" in captured
    assert not out_dir.exists()


def test_list_audio_devices_handles_empty_headless_host(monkeypatch, capsys) -> None:
    fake_sd = SimpleNamespace(
        query_devices=lambda: [],
        query_hostapis=lambda: [],
        default=SimpleNamespace(device=(-1, -1)),
    )
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)
    audio_io.list_audio_devices()
    assert "No audio devices found." in capsys.readouterr().out


def test_cli_input_and_output_device_override_env(monkeypatch) -> None:
    monkeypatch.setattr(config_module, "load_dotenv", None)
    monkeypatch.setattr(
        sys,
        "argv",
        ["main.py", "--diagnose", "--input-device", "2", "--output-device", "USB Speaker"],
    )
    seen: list[tuple[int | str | None, int | str | None]] = []

    def fake_collect(cfg: AppConfig):
        seen.append((cfg.audio_input_device, cfg.audio_output_device))
        return {}

    monkeypatch.setattr(app_main, "collect_diagnostics", fake_collect)
    monkeypatch.setattr(app_main, "print_diagnostics", lambda data: None)
    app_main.main()
    assert seen == [(2, "USB Speaker")]


def test_resample_pcm16_mono_exact_and_fractional_rates() -> None:
    # Same rate is a pass-through.
    raw = struct.pack("<4h", 100, -200, 300, -400)
    assert audio_io.resample_pcm16_mono(raw, 16000, 16000) == raw
    assert audio_io.resample_pcm16_mono(b"", 48000, 16000) == b""

    # 48 kHz -> 16 kHz exact 3:1 decimation preserves every third sample.
    samples_48k = [1000, 1001, 1002, -2000, -2001, -2002, 3000, 3001, 3002]
    pcm_48k = struct.pack(f"<{len(samples_48k)}h", *samples_48k)
    pcm_16k = audio_io.resample_pcm16_mono(pcm_48k, 48000, 16000)
    assert struct.unpack("<3h", pcm_16k) == (1000, -2000, 3000)

    # 44.1 kHz -> 16 kHz fractional linear interpolation yields valid even PCM16.
    ramp_44k = struct.pack("<441h", *[i * 20 for i in range(441)])
    out_16k = audio_io.resample_pcm16_mono(ramp_44k, 44100, 16000)
    assert len(out_16k) % 2 == 0
    unpacked = struct.unpack(f"<{len(out_16k) // 2}h", out_16k)
    assert len(unpacked) == 160
    assert unpacked[0] == 0
    assert unpacked[-1] > unpacked[len(unpacked) // 2] > unpacked[0]

    # Reject malformed inputs.
    with pytest.raises(ValueError, match="complete samples"):
        audio_io.resample_pcm16_mono(b"\x00", 48000, 16000)
    with pytest.raises(ValueError):
        audio_io.resample_pcm16_mono(raw, 0, 16000)


def test_microphone_frame_stream_auto_rate_fallback_and_resampling() -> None:
    calls: list[dict] = []

    class FakeStream:
        def __init__(self, kwargs):
            self.kwargs = kwargs
            self.started = False
            self.stopped = False
            self.closed = False

        def start(self):
            if self.kwargs["samplerate"] == 16000:
                raise RuntimeError("Invalid sample rate")
            self.started = True
            cb = self.kwargs["callback"]
            # Deliver 1536 samples at 48 kHz (32 ms) -> exactly 512 samples at 16 kHz.
            pcm = struct.pack("<1536h", *([4000] * 1536))
            cb(pcm, 1536, None, None)

        def stop(self):
            self.stopped = True

        def close(self):
            self.closed = True

    def fake_raw_input_stream(**kwargs):
        calls.append(dict(kwargs))
        return FakeStream(kwargs)

    fake_sd = SimpleNamespace(
        RawInputStream=fake_raw_input_stream,
        query_devices=lambda kind=None, device=None: {"default_samplerate": 48000.0},
    )

    mic = MicrophoneFrameStream(
        sample_rate=16000,
        frame_ms=32,
        sounddevice_module=fake_sd,
        device="USB Mic",
        input_rate="auto",
    )
    with mic:
        mic.stop()
        chunks = list(mic.chunks(timeout=0.01))

    assert [c["samplerate"] for c in calls] == [16000, 48000]
    assert all(c["device"] == "USB Mic" for c in calls)
    assert len(chunks) == 1
    assert chunks[0].sample_rate == 16000
    assert len(chunks[0].pcm16) == 512 * 2
    assert struct.unpack("<512h", chunks[0].pcm16)[0] == 4000


def test_open_at_input_rate_error_includes_linux_hint() -> None:
    fake_sd = SimpleNamespace(query_devices=lambda **kwargs: {"default_samplerate": 48000.0})
    with pytest.raises(RuntimeError, match="AUDIO_INPUT_SAMPLE_RATE=auto"):
        audio_io.open_at_input_rate(
            fake_sd, 16000, None, None, lambda rate: (_ for _ in ()).throw(OSError("bad rate"))
        )


def test_output_device_passed_only_when_configured(monkeypatch, tmp_path) -> None:
    play_calls: list[dict] = []
    raw_calls: list[dict] = []

    class FakeRawOut:
        def __init__(self, **kwargs):
            raw_calls.append(dict(kwargs))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def write(self, data):
            pass

        def abort(self):
            pass

    fake_sd = SimpleNamespace(
        play=lambda data, sr, **kwargs: play_calls.append(dict(kwargs)),
        wait=lambda: None,
        stop=lambda: None,
        RawOutputStream=FakeRawOut,
    )
    fake_sf = SimpleNamespace(read=lambda path, dtype="float32": ([0.0], 16000))
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)
    monkeypatch.setitem(sys.modules, "soundfile", fake_sf)

    wav = tmp_path / "tone.wav"
    audio_io.write_pcm16_wav(wav, b"\x00\x00" * 16, 16000)

    # Default (None) must NOT pass a device= kwarg.
    audio_io.play_wav(wav)
    CancellableWavPlayer().play_pcm16(b"\x00\x00" * 16, 16000)
    assert play_calls == [{}]
    assert "device" not in raw_calls[0]

    # Explicit device is forwarded.
    audio_io.play_wav(wav, device=2)
    CancellableWavPlayer("HDMI").play_pcm16(b"\x00\x00" * 16, 16000)
    assert play_calls[1] == {"device": 2}
    assert raw_calls[1]["device"] == "HDMI"


def test_record_from_mic_with_explicit_input_rate_resamples(monkeypatch, tmp_path) -> None:
    stream = Mock()
    # 0.05s at 16 kHz = 800 samples -> 2400 samples at 48 kHz.
    stream.read.return_value = (struct.pack("<2400h", *([1234] * 2400)), False)
    seen_kwargs: list[dict] = []

    def fake_raw_input_stream(**kwargs):
        seen_kwargs.append(dict(kwargs))
        return nullcontext(stream)

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(RawInputStream=fake_raw_input_stream))
    monkeypatch.setitem(sys.modules, "soundfile", SimpleNamespace(write=Mock()))

    dest = tmp_path / "mic.wav"
    audio_io.record_from_mic(dest, seconds=0.05, sample_rate=16000, device=1, input_rate=48000)
    assert seen_kwargs[0]["samplerate"] == 48000
    assert seen_kwargs[0]["device"] == 1
    rate, samples = audio_io.read_wav_pcm16_mono(dest)
    assert rate == 16000
    assert len(samples) == 800
    assert samples[0] == 1234


# --------------------------------------------------------------------------- #
# B. POSIX SIGTERM/SIGHUP graceful shutdown & Piper POSIX discovery/isolation
# --------------------------------------------------------------------------- #
def test_graceful_shutdown_signals_installs_triggers_and_restores(monkeypatch) -> None:
    installed: dict[int, object] = {}
    originals: dict[int, object] = {}

    def fake_signal(sig, handler):
        prev = installed.get(sig, f"orig-{sig}")
        originals.setdefault(sig, prev)
        installed[sig] = handler
        return prev

    monkeypatch.setattr(signal, "signal", fake_signal)

    with pytest.raises(KeyboardInterrupt, match="SIGTERM"):
        with app_main._graceful_shutdown_signals():
            assert signal.SIGTERM in installed
            handler = installed[signal.SIGTERM]
            assert callable(handler)
            handler(signal.SIGTERM, None)

    # Original handler must be restored on exit.
    assert installed[signal.SIGTERM] == originals[signal.SIGTERM]


def test_main_sigterm_cancels_streaming_saves_metrics_and_closes_resources(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(config_module, "load_dotenv", None)
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("MEMORY_FILE", str(tmp_path / "memory.json"))
    monkeypatch.setenv("STATE_FILE", str(tmp_path / "emotion_state.json"))
    monkeypatch.setenv("LLM_BACKEND", "mock")
    monkeypatch.setenv("TTS_BACKEND", "mock")
    monkeypatch.setenv("SER_BACKEND", "heuristic")
    monkeypatch.setattr(
        sys, "argv", ["main.py", "--mode", "console", "--text", "你好", "--streaming", "--no-play"]
    )

    closed = {"runtime": False, "generator": False}
    orig_runtime_close = app_main.StreamingResponseRuntime.close
    orig_gen_close = app_main.StrategyGenerator.close

    def tracked_runtime_close(self, **kwargs):
        closed["runtime"] = True
        return orig_runtime_close(self, **kwargs)

    def tracked_gen_close(self):
        closed["generator"] = True
        return orig_gen_close(self)

    def raise_sigterm_during_turn(**kwargs):
        raise KeyboardInterrupt("SIGTERM")

    monkeypatch.setattr(app_main.StreamingResponseRuntime, "close", tracked_runtime_close)
    monkeypatch.setattr(app_main.StrategyGenerator, "close", tracked_gen_close)
    monkeypatch.setattr(app_main, "run_one_streaming_turn", raise_sigterm_during_turn)

    app_main.main()

    assert closed == {"runtime": True, "generator": True}
    state = json.loads((tmp_path / "last_state.json").read_text(encoding="utf-8"))
    assert state["stage"] == "Idle"
    metrics = json.loads((tmp_path / "streaming_metrics.json").read_text(encoding="utf-8"))
    assert metrics["cancelled"] is True
    assert (tmp_path / "streaming_events.json").is_file()


def test_resolve_piper_executable_linux_path_fallback_and_explicit_strictness(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(piper_session, "is_windows_platform", lambda: False)
    default_posix = config_module.default_piper_executable("Linux")
    assert default_posix == Path("tools/piper/piper")

    # Fallback to shutil.which("piper") when bundled Linux binary does not exist.
    fake_sys_piper = tmp_path / "sys_piper"
    fake_sys_piper.write_bytes(b"#!/bin/sh\n")
    monkeypatch.setattr(piper_session.shutil, "which", lambda name: str(fake_sys_piper))
    cfg_default = AppConfig(tts_piper_exe=default_posix)
    assert piper_session.resolve_piper_executable(cfg_default) == fake_sys_piper

    # Fallback to ~/.local/bin/piper when PATH does not contain piper.
    fake_home = tmp_path / "home"
    local_piper = fake_home / ".local" / "bin" / "piper"
    local_piper.parent.mkdir(parents=True)
    local_piper.write_bytes(b"#!/bin/sh\n")
    monkeypatch.setattr(piper_session.shutil, "which", lambda name: None)
    monkeypatch.setattr(piper_session.Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(piper_session, "_is_executable", lambda path: path == local_piper)
    assert piper_session.resolve_piper_executable(cfg_default) == local_piper

    # Explicit non-default path MUST NOT fall back to PATH; it raises FileNotFoundError.
    cfg_explicit = AppConfig(tts_piper_exe=tmp_path / "missing-custom-piper")
    with pytest.raises(FileNotFoundError, match="missing-custom-piper"):
        piper_session.resolve_piper_executable(cfg_explicit)


def test_start_and_kill_piper_posix_session_isolation_and_legacy_popen(monkeypatch) -> None:
    # Simulate POSIX os.killpg availability even when running on Windows.
    killpg_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)), raising=False)
    monkeypatch.setattr(os, "getpgrp", lambda: 1000, raising=False)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(os, "getsid", lambda pid: pid, raising=False)
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)

    # 1. Modern popen receives start_new_session=True and returns child.pid as session_id.
    received_kwargs: dict = {}

    def modern_popen(cmd, **kwargs):
        received_kwargs.update(kwargs)
        return SimpleNamespace(pid=4321, returncode=None, poll=lambda: None, kill=Mock())

    proc, sid = piper_session._start_piper(modern_popen, ["piper"], stdin=subprocess.PIPE)
    assert received_kwargs["start_new_session"] is True
    assert sid == 4321

    piper_session._kill_piper(proc, sid)
    assert killpg_calls == [(4321, 9)]
    proc.kill.assert_not_called()

    # 2. Legacy test stub popen that rejects start_new_session falls back cleanly.
    def legacy_popen(cmd, stdin=None):
        return SimpleNamespace(pid=5555, returncode=None, poll=lambda: None, kill=Mock())

    proc2, sid2 = piper_session._start_piper(legacy_popen, ["piper"], stdin=subprocess.PIPE)
    assert sid2 is None
    piper_session._kill_piper(proc2, sid2)
    proc2.kill.assert_called_once_with()

    # 3. Never kill own process group or already-reaped child.
    own_proc = SimpleNamespace(pid=1000, returncode=None, poll=lambda: None, kill=Mock())
    piper_session._kill_piper(own_proc, 1000)
    assert killpg_calls == [(4321, 9)]
    own_proc.kill.assert_called_once_with()


# --------------------------------------------------------------------------- #
# C. Linux diagnostics, doctor sanitization, serial discovery, and LLM hints
# --------------------------------------------------------------------------- #
def test_linux_diagnostics_collects_and_sanitizes_without_privacy_leaks(
    monkeypatch, tmp_path, capsys
) -> None:
    dev_dir = tmp_path / "dev"
    dev_dir.mkdir()
    (dev_dir / "ttyUSB0").touch()
    (dev_dir / "ttyACM1").touch()
    (dev_dir / "ttyUSB-secret-serial").touch()  # ignored by strict regex
    (dev_dir / "sda1").touch()

    assert serial_out.linux_serial_devices(dev_dir) == ["/dev/ttyACM1", "/dev/ttyUSB0"]

    fake_piper = tmp_path / "piper"
    fake_piper.touch()
    os_release = 'ID=ubuntu\nVERSION_ID="24.04"\nPRETTY_NAME="Secret Host"\n'
    asound_cards = " 0 [PCH            ]: HDA-Intel - HDA Intel PCH\n 1 [Device         ]: USB-Audio\n"

    monkeypatch.setattr(diagnostics.platform, "system", lambda: "Linux")
    monkeypatch.setattr(diagnostics.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(
        diagnostics,
        "_read_linux_text",
        lambda path: os_release if path == "/etc/os-release" else asound_cards,
    )
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.delenv("PULSE_SERVER", raising=False)
    monkeypatch.setattr(diagnostics.os.path, "exists", lambda p: p.endswith("pipewire-0"))
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None)
    monkeypatch.setattr(diagnostics, "_library_found", lambda name: name == "portaudio")
    monkeypatch.setattr(diagnostics, "_linux_groups", lambda: {"audio": True, "dialout": False, "uucp": False})
    monkeypatch.setattr(diagnostics, "linux_serial_devices", lambda: ["/dev/ttyUSB0"])
    monkeypatch.setattr(diagnostics, "serial_permissions", lambda d: {"device": d, "readable": True, "writable": False})
    monkeypatch.setattr(diagnostics.os, "access", lambda p, mode: False)

    data = diagnostics.collect_diagnostics(AppConfig(tts_piper_exe=fake_piper))
    linux = data["linux"]
    assert linux["applicable"] is True
    assert linux["arch"] == "aarch64"
    assert linux["distro"] == {"ID": "ubuntu", "VERSION_ID": "24.04"}
    assert linux["audio_stack"] == {
        "pipewire": True,
        "pulseaudio": False,
        "alsa_cards": 2,
        "xdg_runtime_dir_set": True,
    }
    assert linux["shared_libraries"]["portaudio"] is True
    assert linux["shared_libraries"]["sndfile"] is False
    assert linux["groups"] == {"audio": True, "dialout": False, "uucp": False}
    assert linux["piper_executable_x_ok"] is False

    # Doctor summary keeps only booleans and counts (no usernames, paths, or serial strings).
    summary = workbench_doctor.summarize_linux(data)
    assert summary == {
        "applicable": True,
        "pipewire": True,
        "pulseaudio": False,
        "xdg_runtime_dir_set": True,
        "alsa_cards": 2,
        "portaudio": True,
        "sndfile": False,
        "espeak_ng": False,
        "audio": True,
        "dialout": False,
        "uucp": False,
        "serial_ports": 1,
        "serial_read_write": 0,
    }
    assert "/dev/" not in json.dumps(summary)

    # print_diagnostics outputs actionable hints without leaking configured absolute paths.
    diagnostics.print_diagnostics(data)
    printed = capsys.readouterr().out
    assert "ubuntu 24.04 aarch64" in printed
    assert "chmod +x" in printed
    assert "sudo apt install portaudio19-dev libsndfile1 ffmpeg" in printed
    assert "sudo usermod -aG dialout,audio $USER" in printed
    assert str(tmp_path) not in printed


def test_ollama_error_messages_omit_powershell_on_linux(monkeypatch) -> None:
    gen = llm.StrategyGenerator(AppConfig(llm_model="qwen3:4b-instruct"))

    class FailingReq:
        RequestException = RuntimeError

        @staticmethod
        def get(url, timeout=5):
            raise RuntimeError("down")

    class EmptyTagsReq:
        RequestException = RuntimeError

        @staticmethod
        def get(url, timeout=5):
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"models": []},
                close=lambda: None,
            )

    monkeypatch.setattr(llm, "is_windows_platform", lambda: False)
    with pytest.raises(RuntimeError) as down_err:
        gen._check_ollama(FailingReq())
    assert "PowerShell" not in str(down_err.value)
    assert "ollama serve" in str(down_err.value)

    with pytest.raises(RuntimeError) as missing_err:
        gen._check_ollama(EmptyTagsReq())
    assert "PowerShell" not in str(missing_err.value)
    assert "ollama pull qwen3:4b-instruct" in str(missing_err.value)

    monkeypatch.setattr(llm, "is_windows_platform", lambda: True)
    with pytest.raises(RuntimeError, match="PowerShell command: ollama serve"):
        gen._check_ollama(FailingReq())


# --------------------------------------------------------------------------- #
# D. Packaging metadata, Linux scripts, systemd template, and gitattributes
# --------------------------------------------------------------------------- #
def test_pyproject_toml_metadata_matches_v200() -> None:
    pyproject_path = PROJECT_ROOT / "pyproject.toml"
    assert pyproject_path.is_file()
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data["project"]
    assert project["name"] == "srtp-voice"
    assert project["version"] == "2.0.0"
    assert project["requires-python"] == ">=3.11"
    assert project["scripts"]["srtp-voice"] == "main:main"
    deps = "\n".join(project["dependencies"])
    for pkg in ("sounddevice", "soundfile", "requests", "python-dotenv", "pyserial", "edge-tts"):
        assert pkg in deps
    assert "faster-whisper" in project["optional-dependencies"]["asr"]
    assert "funasr" in project["optional-dependencies"]["ser"]


def test_linux_scripts_and_systemd_unit_have_lf_endings_and_valid_structure() -> None:
    files = (
        PROJECT_ROOT / ".gitattributes",
        PROJECT_ROOT / "scripts/linux/setup.sh",
        PROJECT_ROOT / "scripts/linux/run.sh",
        PROJECT_ROOT / "scripts/linux/srtp-voice.service.example",
    )
    for path in files:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}"
        assert b"\r\n" not in raw, f"CRLF found in {path}"

    gitattrs = (PROJECT_ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "*.sh text eol=lf" in gitattrs
    assert "scripts/linux/* text eol=lf" in gitattrs

    setup_text = (PROJECT_ROOT / "scripts/linux/setup.sh").read_text(encoding="utf-8")
    assert setup_text.startswith("#!/usr/bin/env bash\nset -euo pipefail\n")
    for flag in ("--with-asr", "--with-ser", "--check-only", "--install-sys-deps"):
        assert flag in setup_text
    assert "main.py --diagnose" in setup_text
    assert "C:\\" not in setup_text

    run_text = (PROJECT_ROOT / "scripts/linux/run.sh").read_text(encoding="utf-8")
    assert run_text.startswith("#!/usr/bin/env bash\nset -euo pipefail\n")
    assert 'exec "$PYTHON_BIN" main.py "$@"' in run_text

    service_text = (PROJECT_ROOT / "scripts/linux/srtp-voice.service.example").read_text(encoding="utf-8")
    assert "[Unit]" in service_text and "[Service]" in service_text and "[Install]" in service_text
    assert "KillSignal=SIGTERM" in service_text
    assert "scripts/linux/run.sh" in service_text

    # On Linux CI (or hosts with bash), validate shell syntax with bash -n.
    if os.name == "posix" and shutil.which("bash"):
        for script in (PROJECT_ROOT / "scripts/linux/setup.sh", PROJECT_ROOT / "scripts/linux/run.sh"):
            result = subprocess.run(
                ["bash", "-n", str(script)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.returncode == 0, f"bash -n failed for {script}: {result.stderr}"


def test_linux_diagnostics_probe_paths_false_never_calls_path_exists(monkeypatch) -> None:
    monkeypatch.setattr(diagnostics.platform, "system", lambda: "Linux")
    monkeypatch.setattr(diagnostics, "_collect_audio_environment", lambda: {})
    monkeypatch.setattr(diagnostics, "_read_linux_text", lambda path: "")
    monkeypatch.setattr(diagnostics, "_linux_groups", lambda: {"audio": False, "dialout": False, "uucp": False})
    monkeypatch.setattr(diagnostics, "linux_serial_devices", lambda: [])

    def denied(self):
        pytest.fail("probe_paths=False must not call Path.exists on Linux")

    monkeypatch.setattr(Path, "exists", denied)
    report = diagnostics.collect_diagnostics(AppConfig(), probe_paths=False)
    assert report["linux"]["applicable"] is True
    assert report["linux"]["piper_executable_x_ok"] is None
    assert all(item["probed"] is False for item in report["paths"].values())


def test_host_platform_diagnostics_and_doctor_smoke() -> None:
    cfg = AppConfig()
    data = diagnostics.collect_diagnostics(cfg)
    report = workbench_doctor.collect_doctor_report(cfg=cfg)
    if sys.platform == "linux":
        assert data["linux"]["applicable"] is True
        assert isinstance(data["linux"]["arch"], str) and data["linux"]["arch"]
        assert isinstance(data["linux"]["audio_stack"]["alsa_cards"], int)
        assert report["linux"]["applicable"] is True
    else:
        assert data["linux"] == {"applicable": False}
        assert report["linux"] == {"applicable": False}
    assert report["severity"] in {"ok", "warning"}
