from __future__ import annotations

import math
import struct
import wave
from collections import deque
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import List

from .config import AppConfig
from .utils import close_quietly, require_int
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


def device_options(device: int | str | None) -> dict:
    return {} if device is None else {"device": device}


def list_audio_devices() -> None:
    """Enumerate only. Never open a stream or initialize the voice pipeline."""
    try:
        import sounddevice as sd

        devices = sd.query_devices()
        apis = sd.query_hostapis()
        defaults = sd.default.device
    except Exception as exc:
        print(f"[WARNING] Cannot enumerate audio devices ({type(exc).__name__}). Check sounddevice/PortAudio.")
        return
    print("Index  Name | Host API | Input channels | Output channels | Default rate | Defaults")
    if not devices:
        print("No audio devices found.")
    default_pair = tuple(defaults) if isinstance(defaults, (list, tuple)) and len(defaults) >= 2 else (-1, -1)
    for index, info in enumerate(devices):
        flags = [kind for i, kind in enumerate(("input", "output")) if index == default_pair[i]]
        hostapi_idx = info.get("hostapi")
        api = (
            apis[hostapi_idx].get("name", "unknown")
            if isinstance(hostapi_idx, int) and 0 <= hostapi_idx < len(apis)
            else "unknown"
        )
        rate = info.get("default_samplerate")
        rate_text = f"{rate:g} Hz" if isinstance(rate, (int, float)) else "unknown"
        print(f"{index:>5}  {info.get('name', 'unknown')} | {api} | {info.get('max_input_channels', 0)} | "
              f"{info.get('max_output_channels', 0)} | {rate_text} | {', '.join(flags)}")


def _interpolate(pcm, src_rate, dst_rate, count, phase=0) -> bytes:
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    if not phase and src_rate % dst_rate == 0:
        values = samples[::src_rate // dst_rate][:count]
    else:
        values = []
        for _ in range(count):
            index, fraction = divmod(phase, dst_rate)
            left = samples[index]
            right = samples[min(index + 1, len(samples) - 1)]
            values.append(left + round((right - left) * fraction / dst_rate))
            phase += src_rate
    return struct.pack(f"<{count}h", *values)


def resample_pcm16_mono(pcm16: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Resample a complete mono little-endian PCM16 clip, holding the last sample at EOF."""
    require_int(src_rate, "src_rate", positive=True)
    require_int(dst_rate, "dst_rate", positive=True)
    if len(pcm16) % 2:
        raise ValueError("PCM16 requires complete samples")
    if src_rate == dst_rate or not pcm16:
        return pcm16
    count = max(1, round(len(pcm16) // 2 * dst_rate / src_rate))
    return _interpolate(pcm16, src_rate, dst_rate, count)


class PCM16FrameResampler:
    """Keep fractional source position between frames, including 44.1 kHz / 32 ms."""

    def __init__(self, src_rate: int, dst_rate: int, samples: int):
        self.src_rate, self.dst_rate, self.samples = src_rate, dst_rate, samples
        self._pending = bytearray()
        self._phase = 0

    def feed(self, pcm: bytes):
        if self.src_rate == self.dst_rate:
            yield pcm
            return
        self._pending.extend(pcm)
        while True:
            advance, phase = divmod(self._phase + self.samples * self.src_rate, self.dst_rate)
            last = self._phase + (self.samples - 1) * self.src_rate
            needed = max(advance, 1 + (last + self.dst_rate - 1) // self.dst_rate)
            if len(self._pending) < needed * 2:
                return
            frame = _interpolate(self._pending[:needed * 2], self.src_rate, self.dst_rate,
                                 self.samples, self._phase)
            del self._pending[:advance * 2]
            self._phase = phase
            yield frame


def open_at_input_rate(sd, sample_rate, input_rate, device, open_stream):
    """Retry only opening/starting the stream, never an in-progress recording."""
    first = sample_rate if input_rate in (None, "auto") else input_rate
    require_int(first, "audio input rate", positive=True)
    try:
        try:
            return open_stream(first)
        except Exception:
            if input_rate != "auto":
                raise
            info = sd.query_devices(kind="input", **device_options(device))
            fallback = round(info["default_samplerate"])
            if fallback <= 0 or fallback == first:
                raise
            return open_stream(fallback)
    except Exception as exc:
        raise RuntimeError(
            f"Cannot open microphone ({exc}). Check --list-audio-devices and Linux ALSA/USB "
            "permissions or set AUDIO_INPUT_SAMPLE_RATE=auto."
        ) from exc


@contextmanager
def _recording_frames(sd, sample_rate, samples, device, input_rate):
    with ExitStack() as stack:
        def start(rate):
            blocksize = math.ceil(samples * rate / sample_rate)
            stream = sd.RawInputStream(samplerate=rate, channels=1, dtype="int16",
                                       blocksize=blocksize, **device_options(device))
            try:
                return stack.enter_context(stream), rate, blocksize
            except BaseException:
                close_quietly(stream)
                raise

        stream, rate, blocksize = open_at_input_rate(sd, sample_rate, input_rate, device, start)
        converter = PCM16FrameResampler(rate, sample_rate, samples)

        def frames():
            while True:
                data, _ = stream.read(blocksize)
                yield from converter.feed(bytes(data))

        yield frames()


def record_from_mic(path: Path, seconds: float, sample_rate: int = 16000, *,
                    device: int | str | None = None, input_rate: int | str | None = None) -> None:
    """Record a fixed duration from the microphone."""
    try:
        import sounddevice as sd
        import soundfile as sf
    except ImportError as exc:
        raise RuntimeError("mic mode requires sounddevice and soundfile: pip install sounddevice soundfile") from exc

    path.parent.mkdir(parents=True, exist_ok=True)
    samples = int(seconds * sample_rate)
    if input_rate is not None:
        with _recording_frames(sd, sample_rate, samples, device, input_rate) as frames:
            write_pcm16_wav(path, next(frames), sample_rate)
        return
    audio = open_at_input_rate(
        sd, sample_rate, None, device,
        lambda rate: sd.rec(samples, samplerate=rate, channels=1, dtype="float32", **device_options(device)),
    )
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
    with _recording_frames(sd, cfg.sample_rate, frame_samples, cfg.audio_input_device,
                           cfg.audio_input_sample_rate) as frames:
        noise_rms_values: List[float] = []
        for _ in range(calibration_frames):
            frame = next(frames)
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
            frame = next(frames)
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


def play_wav(path: Path, *, device: int | str | None = None) -> None:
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
    sd.play(data, sr, **device_options(device))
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
