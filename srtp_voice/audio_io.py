from __future__ import annotations

import math
import struct
import wave
from collections import deque
from pathlib import Path
from typing import List

from .config import AppConfig
from .vad import EnergyVAD, frame_rms, save_pcm16_wav


class NoSpeechDetectedError(RuntimeError):
    pass


def _validate_vad_timing(cfg: AppConfig) -> None:
    available_listening_ms = cfg.max_record_seconds * 1000 - cfg.vad_calibration_ms
    if available_listening_ms < cfg.min_speech_ms:
        raise ValueError(
            "Invalid VAD timing: available listening time after calibration is too short. "
            f"MAX_RECORD_SECONDS={cfg.max_record_seconds}, "
            f"VAD_CALIBRATION_MS={cfg.vad_calibration_ms}, "
            f"MIN_SPEECH_MS={cfg.min_speech_ms}. "
            "Increase MAX_RECORD_SECONDS, reduce VAD_CALIBRATION_MS, or reduce MIN_SPEECH_MS."
        )


def _rms_pcm16(frame: bytes) -> float:
    return frame_rms(frame[:len(frame) // 2 * 2]) if frame else 0.0


def _quantile(values: List[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * ratio) - 1))
    return ordered[index]


def make_dummy_wav(path: Path, seconds: float = 1.0, sample_rate: int = 16000) -> None:
    """Generate a short placeholder WAV for console mode."""
    pcm = bytearray()
    for i in range(int(seconds * sample_rate)):
        sample = int(1200 * math.sin(2 * math.pi * 440 * i / sample_rate))
        pcm.extend(struct.pack("<h", sample))
    write_pcm16_wav(path, pcm, sample_rate)


def write_pcm16_wav(path: Path, pcm: bytes, sample_rate: int = 16000) -> None:
    save_pcm16_wav(path, [pcm], sample_rate)


def record_from_mic(path: Path, seconds: float, sample_rate: int = 16000) -> None:
    """Record a fixed duration from the microphone."""
    try:
        import sounddevice as sd
        import soundfile as sf
    except ImportError as exc:
        raise RuntimeError("mic mode requires sounddevice and soundfile: pip install sounddevice soundfile") from exc

    path.parent.mkdir(parents=True, exist_ok=True)
    audio = sd.rec(int(seconds * sample_rate), samplerate=sample_rate, channels=1, dtype="float32")
    sd.wait()
    sf.write(str(path), audio, sample_rate)


def record_until_silence(path: Path, cfg: AppConfig) -> None:
    """Record until EnergyVAD sees sustained speech and then sustained silence."""
    _validate_vad_timing(cfg)

    try:
        import sounddevice as sd
    except ImportError as exc:
        raise RuntimeError("vad mode requires sounddevice: pip install sounddevice") from exc

    if cfg.vad_backend != "energy":
        raise NotImplementedError("Only energy VAD is available in the current runnable version")

    frame_samples = int(cfg.sample_rate * cfg.frame_ms / 1000)
    frame_bytes = frame_samples * 2
    max_frames = int(cfg.max_record_seconds * 1000 / cfg.frame_ms)
    silence_frames_needed = max(1, int(cfg.silence_ms / cfg.frame_ms))
    min_speech_frames = max(1, int(cfg.min_speech_ms / cfg.frame_ms))
    pre_roll_frames = max(0, int(cfg.pre_roll_ms / cfg.frame_ms))
    calibration_frames = max(0, int(cfg.vad_calibration_ms / cfg.frame_ms))

    # Keep the trigger frame itself, even with zero pre-roll.
    pre_roll: deque[bytes] = deque(maxlen=max(1, pre_roll_frames))
    recorded: List[bytes] = []
    speech_frames = 0
    silence_frames = 0
    started = False

    print("      正在监听，请先短暂保持安静，然后说话。")
    with sd.RawInputStream(
        samplerate=cfg.sample_rate,
        channels=1,
        dtype="int16",
        blocksize=frame_samples,
    ) as stream:
        noise_rms_values: List[float] = []
        for _ in range(calibration_frames):
            data, overflowed = stream.read(frame_samples)
            frame = bytes(data)
            if len(frame) == frame_bytes:
                noise_rms_values.append(_rms_pcm16(frame))

        noise_floor = _quantile(noise_rms_values, 0.95)
        effective_start_threshold = max(
            cfg.vad_threshold,
            noise_floor * cfg.vad_noise_multiplier,
        )
        effective_release_threshold = effective_start_threshold * cfg.vad_release_ratio
        start_vad = EnergyVAD(threshold=effective_start_threshold)
        release_vad = EnergyVAD(threshold=effective_release_threshold)

        print(
            "      VAD calibration: "
            f"noise_floor={noise_floor:.5f}, "
            f"configured_threshold={cfg.vad_threshold:.5f}, "
            f"effective_start_threshold={effective_start_threshold:.5f}, "
            f"effective_release_threshold={effective_release_threshold:.5f}"
        )

        for frame_index in range(max(0, max_frames - calibration_frames)):
            data, overflowed = stream.read(frame_samples)
            frame = bytes(data)
            if len(frame) != frame_bytes:
                continue

            result = release_vad.predict(frame) if started else start_vad.predict(frame)
            if cfg.vad_debug and frame_index % 10 == 0:
                threshold = effective_release_threshold if started else effective_start_threshold
                print(
                    "      [VAD debug] "
                    f"rms={result.rms:.5f}, threshold={threshold:.5f}, "
                    f"started={started}, speech_frames={speech_frames}, silence_frames={silence_frames}"
                )

            if not started:
                pre_roll.append(frame)
                speech_frames = speech_frames + 1 if result.is_speech else max(0, speech_frames - 1)
                if speech_frames >= min_speech_frames:
                    started = True
                    recorded.extend(pre_roll)
                    print(f"      VAD 触发，开始缓存语音：rms={result.rms:.3f}, speech_frames={speech_frames}")
                continue

            recorded.append(frame)
            silence_frames = 0 if result.is_speech else silence_frames + 1

            if silence_frames >= silence_frames_needed:
                print("      检测到静音，结束录音。")
                break

    if not recorded:
        raise NoSpeechDetectedError("未检测到有效语音，本轮结束")

    write_pcm16_wav(path, b"".join(recorded), sample_rate=cfg.sample_rate)


def play_wav(path: Path) -> None:
    """Play a WAV file when playback dependencies are installed."""
    try:
        import sounddevice as sd
        import soundfile as sf
    except ImportError:
        print(f"      playback dependencies not installed; audio file generated: {path}")
        return

    if not path.exists():
        print(f"      audio file does not exist: {path}")
        return
    data, sr = sf.read(str(path), dtype="float32")
    sd.play(data, sr)
    sd.wait()


def read_wav_frames(path: Path) -> tuple[wave._wave_params, bytes]:
    with wave.open(str(path), "rb") as wf:
        return wf.getparams(), wf.readframes(wf.getnframes())


def pcm16_mono(raw: bytes, channels: int, *, quantize=int) -> list[int]:
    """Audio and lips truncate toward zero. Prosody historically rounds instead."""
    values = struct.unpack(f"<{len(raw) // 2}h", raw)
    if channels == 1:
        return list(values)
    return [quantize(sum(values[i:i + channels]) / channels) for i in range(0, len(values), channels)]


def read_wav_pcm16_mono(path: Path) -> tuple[int, List[int]]:
    params, raw = read_wav_frames(path)
    return params.framerate, pcm16_mono(raw, params.nchannels) if params.sampwidth == 2 else []
