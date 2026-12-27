from __future__ import annotations

import os
import platform
from dataclasses import dataclass, field
from pathlib import Path

from .utils import _clamp

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

_TRUE = {"1", "true", "yes", "on"}



def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in _TRUE


def env_text(name: str, default: str | None = None) -> str | None:
    return os.getenv(name, "").strip() or default


def parse_audio_device(value: str | None) -> int | str | None:
    text = (value or "").strip()
    return int(text) if text.isdecimal() else text or None


def _input_rate() -> int | str | None:
    value = env_text("AUDIO_INPUT_SAMPLE_RATE")
    if value is None or value.lower() == "auto":
        return "auto" if value else None
    if value.isdecimal() and int(value) > 0:
        return int(value)
    raise ValueError("AUDIO_INPUT_SAMPLE_RATE must be blank, auto or a positive integer")


def _strict_bool(name: str, default: bool, error: str) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in _TRUE:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} {error}")


def env_asr_partials_enabled() -> bool:
    return _strict_bool("STREAM_ASR_PARTIALS_ENABLED", True, "only accepts 1/true/yes/on or 0/false/no/off")


def env_warmup_enabled() -> bool:
    return _strict_bool("STREAM_TTS_WARMUP", False, "must be a boolean")


def _optional_path(name: str) -> Path | None:
    value = env_text(name)
    return Path(value) if value else None


def env_bounded_float(name: str, default: float, minimum: float, maximum: float) -> float:
    return _clamp(os.getenv(name, str(default)), minimum, maximum, default)


def env_bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def derive_url(base_url: str, endpoint: str) -> str:
    return f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"


def is_windows_platform(system_name: str | None = None) -> bool:
    name = platform.system() if system_name is None else system_name
    return name.strip().lower() == "windows"


def default_piper_executable(system_name: str | None = None) -> Path:
    filename = "piper.exe" if is_windows_platform(system_name) else "piper"
    return Path("tools") / "piper" / filename


@dataclass
class AppConfig:
    """全局配置。

    - 音频采集：16 kHz / mono / 16-bit PCM
    - 对话控制：Idle -> Listening -> Thinking -> Speaking
    - VAD：EnergyVAD
    - ASR：mock / faster_whisper
    - SER：heuristic / sensevoice
    - TTS：mock / edge_tts / piper
    """

    sample_rate: int = 16000
    output_dir: Path = Path("outputs")
    memory_file: Path = Path("outputs/memory.json")
    state_file: Path = Path("outputs/emotion_state.json")
    max_history_turns: int = 3

    # VAD / 录音控制
    vad_backend: str = "energy"
    vad_threshold: float = 0.004
    frame_ms: int = 32
    min_speech_ms: int = 160
    silence_ms: int = 1000
    max_record_seconds: float = 15.0
    pre_roll_ms: int = 400
    vad_calibration_ms: int = 800
    vad_noise_multiplier: float = 3.0
    vad_release_ratio: float = 0.60
    vad_debug: bool = False

    # LLM uses local runtimes only. Ollama is the default runtime.
    llm_backend: str = "ollama"  # mock / ollama / lmstudio
    llm_model: str = "qwen3:4b-instruct"
    # Avoid localhost IPv6 connection fallback delays on IPv4-only servers.
    # Explicit remote/IPv6 endpoints from the environment remain unchanged.
    llm_ollama_base_url: str = "http://127.0.0.1:11434"
    llm_ollama_chat_url: str = "http://127.0.0.1:11434/api/chat"
    llm_lmstudio_base_url: str = "http://localhost:1234"
    llm_lmstudio_chat_url: str = "http://localhost:1234/v1/chat/completions"
    llm_fallback_to_mock: bool = False
    llm_temperature: float = 0.0
    llm_max_tokens: int = 512
    llm_context_tokens: int = 8192
    llm_timeout_seconds: int = 180

    # TTS: mock beep WAV, edge-tts, or local Piper.
    tts_backend: str = "mock"  # mock / edge_tts / piper
    tts_voice: str = "zh-CN-XiaoxiaoNeural"
    tts_piper_exe: Path = field(default_factory=default_piper_executable)
    tts_piper_model: Path = Path("models/piper/zh_CN-huayan-medium/model.onnx")
    tts_piper_config: Path | None = None
    tts_piper_timeout_seconds: int = 60
    tts_piper_extra_args: str | None = None
    tts_piper_espeak_data: Path | None = None
    tts_piper_use_json_input: bool = False
    # Reuse one long-lived piper process for streamed sentences (opt-out with 0).
    tts_piper_persistent: bool = True

    # ASR: lightweight mock or local faster-whisper.
    asr_backend: str = "mock"  # mock / faster_whisper
    asr_model: str = "small"
    asr_device: str = "cpu"
    asr_compute_type: str = "int8"
    asr_language: str = "zh"
    asr_cpu_threads: int = 4
    asr_beam_size: int = 1
    asr_vad_filter: bool = True
    asr_min_silence_ms: int = 500
    asr_condition_on_previous_text: bool = False
    # Stream PCM16 snapshots directly into the ASR model (no temporary WAV).
    stream_asr_in_memory: bool = True
    # Reuse one private HTTP session for streaming Ollama requests.
    stream_llm_reuse_http: bool = True

    # V1.8 streaming is opt-in at the CLI; these bound callback and worker queues.
    stream_audio_queue_size: int = 32
    stream_tts_queue_size: int = 4
    stream_sentence_min_chars: int = 12
    stream_sentence_max_chars: int = 80
    stream_sentence_max_wait_seconds: float = 0.8
    # Prefer real sentence boundaries: commas and enumeration marks no longer
    # reset a sentence, they are only used as bounded fallback breaks.
    stream_natural_boundaries: bool = True
    # Optional streaming Piper warmup before the first Listening turn.
    stream_tts_warmup: bool = False
    stream_asr_partial_interval_seconds: float = 0.8
    # First-response priority: True keeps the incremental partial previews,
    # False stops submitting them while VAD/collection/final ASR stay intact.
    stream_asr_partials_enabled: bool = True
    stream_barge_in_enabled: bool = False

    # SER: lightweight heuristic by default; SenseVoice uses a local model only.
    ser_backend: str = "heuristic"  # heuristic / sensevoice
    ser_model: Path | None = None
    ser_device: str = "cpu"
    ser_language: str = "zh"
    ser_fallback_to_heuristic: bool = True

    # 情绪平滑使用 EMA。
    emotion_smooth_alpha: float = 0.35
    emotion_decay_half_life_seconds: float = 120.0
    emotion_max_step: float = 0.25

    # Appended to preserve existing positional construction.
    stream_llm_precheck_ttl_seconds: float = 0.0
    llm_ollama_keep_alive: str | None = None
    llm_ollama_think: bool | None = None
    stream_llm_warmup: bool = False
    stream_parallel_ser: bool = True
    tts_piper_raw_stream: bool = False
    audio_input_device: int | str | None = None
    audio_output_device: int | str | None = None
    audio_input_sample_rate: int | str | None = None

    @classmethod
    def from_env(cls) -> "AppConfig":
        if load_dotenv is not None:
            project_root = Path(__file__).resolve().parents[1]
            load_dotenv(project_root / ".env")

        ollama_base_url = env_text("LLM_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
        ollama_chat_url = env_text("LLM_OLLAMA_CHAT_URL") or derive_url(ollama_base_url, "/api/chat")
        lmstudio_base_url = env_text("LLM_LMSTUDIO_BASE_URL", "http://localhost:1234")
        lmstudio_chat_url = env_text("LLM_LMSTUDIO_CHAT_URL") or derive_url(
            lmstudio_base_url,
            "/v1/chat/completions",
        )

        return cls(
            sample_rate=int(os.getenv("SAMPLE_RATE", "16000")),
            audio_input_device=parse_audio_device(env_text("AUDIO_INPUT_DEVICE")),
            audio_output_device=parse_audio_device(env_text("AUDIO_OUTPUT_DEVICE")),
            audio_input_sample_rate=_input_rate(),
            output_dir=Path(os.getenv("OUTPUT_DIR", "outputs")),
            memory_file=Path(os.getenv("MEMORY_FILE", "outputs/memory.json")),
            state_file=Path(os.getenv("STATE_FILE", "outputs/emotion_state.json")),
            max_history_turns=int(os.getenv("MAX_HISTORY_TURNS", "3")),
            vad_backend=os.getenv("VAD_BACKEND", "energy"),
            vad_threshold=max(float(os.getenv("VAD_THRESHOLD", "0.004")), 1e-9),
            frame_ms=int(os.getenv("FRAME_MS", "32")),
            min_speech_ms=max(1, int(os.getenv("MIN_SPEECH_MS", "160"))),
            silence_ms=max(1, int(os.getenv("SILENCE_MS", "1000"))),
            max_record_seconds=max(0.001, float(os.getenv("MAX_RECORD_SECONDS", "15"))),
            pre_roll_ms=max(0, int(os.getenv("PRE_ROLL_MS", "400"))),
            vad_calibration_ms=max(0, int(os.getenv("VAD_CALIBRATION_MS", "800"))),
            vad_noise_multiplier=max(1.0, float(os.getenv("VAD_NOISE_MULTIPLIER", "3.0"))),
            vad_release_ratio=min(1.0, max(1e-9, float(os.getenv("VAD_RELEASE_RATIO", "0.60")))),
            vad_debug=env_bool("VAD_DEBUG", False),
            llm_backend=os.getenv("LLM_BACKEND", "ollama"),
            llm_model=os.getenv("LLM_MODEL", "qwen3:4b-instruct"),
            llm_ollama_base_url=ollama_base_url,
            llm_ollama_chat_url=ollama_chat_url,
            llm_lmstudio_base_url=lmstudio_base_url,
            llm_lmstudio_chat_url=lmstudio_chat_url,
            llm_fallback_to_mock=env_bool("LLM_FALLBACK_TO_MOCK", False),
            llm_temperature=float(os.getenv("LLM_TEMPERATURE", "0")),
            llm_max_tokens=int(os.getenv("LLM_MAX_TOKENS", "512")),
            llm_context_tokens=int(os.getenv("LLM_CONTEXT_TOKENS", "8192")),
            llm_timeout_seconds=int(os.getenv("LLM_TIMEOUT_SECONDS", "180")),
            tts_backend=os.getenv("TTS_BACKEND", "mock"),
            tts_voice=os.getenv("TTS_VOICE", "zh-CN-XiaoxiaoNeural"),
            tts_piper_exe=Path(
                env_text("TTS_PIPER_EXE", str(default_piper_executable()))
            ),
            tts_piper_model=Path(env_text("TTS_PIPER_MODEL", "models/piper/zh_CN-huayan-medium/model.onnx")),
            tts_piper_config=_optional_path("TTS_PIPER_CONFIG"),
            tts_piper_timeout_seconds=max(1, int(os.getenv("TTS_PIPER_TIMEOUT_SECONDS", "60"))),
            tts_piper_extra_args=env_text("TTS_PIPER_EXTRA_ARGS"),
            tts_piper_espeak_data=_optional_path("TTS_PIPER_ESPEAK_DATA"),
            tts_piper_use_json_input=env_bool("TTS_PIPER_USE_JSON_INPUT", False),
            tts_piper_persistent=env_bool("TTS_PIPER_PERSISTENT", True),
            asr_backend=os.getenv("ASR_BACKEND", "mock"),
            asr_model=env_text("ASR_MODEL", "small"),
            asr_device=env_text("ASR_DEVICE", "cpu"),
            asr_compute_type=env_text("ASR_COMPUTE_TYPE", "int8"),
            asr_language=env_text("ASR_LANGUAGE", "zh"),
            asr_cpu_threads=max(1, int(os.getenv("ASR_CPU_THREADS", "4"))),
            asr_beam_size=max(1, int(os.getenv("ASR_BEAM_SIZE", "1"))),
            asr_vad_filter=env_bool("ASR_VAD_FILTER", True),
            asr_min_silence_ms=max(1, int(os.getenv("ASR_MIN_SILENCE_MS", "500"))),
            asr_condition_on_previous_text=env_bool("ASR_CONDITION_ON_PREVIOUS_TEXT", False),
            stream_asr_in_memory=env_bool("STREAM_ASR_IN_MEMORY", True),
            stream_llm_reuse_http=env_bool("STREAM_LLM_REUSE_HTTP", True),
            stream_llm_precheck_ttl_seconds=env_bounded_float(
                "STREAM_LLM_PRECHECK_TTL_SECONDS", 0.0, 0.0, 86400.0
            ),
            llm_ollama_keep_alive=env_text("LLM_OLLAMA_KEEP_ALIVE"),
            llm_ollama_think=(
                _strict_bool("LLM_OLLAMA_THINK", False, "must be a boolean")
                if "LLM_OLLAMA_THINK" in os.environ else None
            ),
            stream_llm_warmup=_strict_bool("STREAM_LLM_WARMUP", False, "must be a boolean"),
            stream_parallel_ser=_strict_bool("STREAM_PARALLEL_SER", True, "must be a boolean"),
            tts_piper_raw_stream=_strict_bool("TTS_PIPER_RAW_STREAM", False, "must be a boolean"),
            stream_audio_queue_size=env_bounded_int("STREAM_AUDIO_QUEUE_SIZE", 32, 1, 4096),
            stream_tts_queue_size=env_bounded_int("STREAM_TTS_QUEUE_SIZE", 4, 1, 256),
            stream_sentence_min_chars=env_bounded_int("STREAM_SENTENCE_MIN_CHARS", 12, 1, 1000),
            stream_sentence_max_chars=env_bounded_int("STREAM_SENTENCE_MAX_CHARS", 80, 1, 10000),
            stream_sentence_max_wait_seconds=env_bounded_float(
                "STREAM_SENTENCE_MAX_WAIT_SECONDS", 0.8, 0.01, 60.0
            ),
            stream_natural_boundaries=env_bool("STREAM_NATURAL_BOUNDARIES", True),
            stream_tts_warmup=env_warmup_enabled(),
            stream_asr_partial_interval_seconds=env_bounded_float(
                "STREAM_ASR_PARTIAL_INTERVAL_SECONDS", 0.8, 0.05, 60.0
            ),
            stream_asr_partials_enabled=env_asr_partials_enabled(),
            stream_barge_in_enabled=env_bool("STREAM_BARGE_IN_ENABLED", False),
            ser_backend=env_text("SER_BACKEND", "heuristic"),
            ser_model=_optional_path("SER_MODEL"),
            ser_device=env_text("SER_DEVICE", "cpu"),
            ser_language=env_text("SER_LANGUAGE", "zh"),
            ser_fallback_to_heuristic=env_bool("SER_FALLBACK_TO_HEURISTIC", True),
            emotion_smooth_alpha=env_bounded_float("EMOTION_SMOOTH_ALPHA", 0.35, 0.0, 1.0),
            emotion_decay_half_life_seconds=env_bounded_float(
                "EMOTION_DECAY_HALF_LIFE_SECONDS",
                120.0,
                1.0,
                86400.0,
            ),
            emotion_max_step=env_bounded_float("EMOTION_MAX_STEP", 0.25, 0.001, 2.0),
        )
