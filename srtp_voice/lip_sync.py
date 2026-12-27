from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from .audio_io import pcm16_mono, read_wav_frames
from .prosody import _frame_rms_values


def generate_lip_sync_from_wav(
    wav_path: Path,
    frame_ms: int = 40,
    min_open: float = 0.10,
    max_open: float = 0.95,
) -> Dict[str, Any]:
    if not wav_path.exists():
        raise FileNotFoundError(f"reply wav not found: {wav_path}")

    params, raw = read_wav_frames(wav_path)
    if params.sampwidth != 2:
        return {"method": "unsupported_wav_format", "frame_ms": frame_ms, "frames": []}
    return generate_lip_sync_from_pcm16(raw, params.framerate, params.nchannels, frame_ms, min_open, max_open)


def generate_lip_sync_from_pcm16(
    pcm16: bytes, sample_rate: int, channels: int = 1, frame_ms: int = 40,
    min_open: float = 0.10, max_open: float = 0.95,
) -> Dict[str, Any]:
    """Compute frame openings from interleaved little-endian signed PCM16."""
    if isinstance(channels, bool) or not isinstance(channels, int) or channels < 1:
        raise ValueError("channels must be a positive integer")
    values = pcm16_mono(pcm16, channels)
    frame_samples = max(1, int(sample_rate * frame_ms / 1000))
    rms_values = _frame_rms_values(values, frame_samples)

    peak = max(max(rms_values, default=0.0), 1e-6)
    frames = []

    for idx, rms in enumerate(rms_values):
        norm = min(1.0, rms / peak)
        mouth_open = min_open + (max_open - min_open) * norm
        frames.append({
            "t_ms": idx * frame_ms,
            "mouth_open": round(float(mouth_open), 3),
        })

    return {
        "method": "short_time_energy",
        "frame_ms": frame_ms,
        "sample_rate": sample_rate,
        "frames": frames,
    }


def build_energy_lip_sync(wav_path: Path) -> Dict[str, Any]:
    return generate_lip_sync_from_wav(wav_path)
