"""Local latency probes using fixed public inputs. Never record or play audio.

Usage: python -m tools.benchmark_piper --mode persistent --output outputs/NEW_DIR
Use raw for stdout PCM, micro for synthetic DSP, ASR/SER and loopback HTTP.
Output must be a new directory beneath this repository's outputs directory.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import sys
import threading
import time
import wave
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from srtp_voice.config import AppConfig
from srtp_voice.tts import TTSAdapter
from tools.workbench import PROJECT_ROOT, resolve_project_path

PUBLIC_TEXTS = (
    "可以试试凉拌黄瓜，清爽，也容易做。",
    "先把番茄切块，再把鸡蛋炒熟。",
    "水开以后转小火，慢慢煮十分钟。",
    "如果喜欢酸一点，可以多放半个番茄。",
    "这三道菜搭配米饭就很好。",
    "你想先听哪一道的具体做法？",
)


def new_output_directory(value: str) -> Path:
    output = resolve_project_path(value, root=PROJECT_ROOT)
    allowed = (PROJECT_ROOT / "outputs").resolve()
    if allowed not in output.parents:
        raise ValueError("benchmark output must be a new directory under outputs/")
    if output.exists():
        raise FileExistsError("benchmark refuses to overwrite an existing directory")
    return output


def benchmark(cfg: AppConfig, output: Path, mode: str, *, warmup: bool = False) -> dict:
    if mode not in {"one-shot", "persistent", "raw"}:
        raise ValueError("unknown benchmark mode")
    if warmup and mode != "persistent":
        raise ValueError("--warmup requires --mode persistent")
    # The benchmark is explicitly real Piper, regardless of the app's mock default.
    from dataclasses import replace

    cfg = replace(cfg, tts_backend="piper", tts_piper_persistent=mode == "persistent")
    if mode == "raw" or hasattr(cfg, "tts_piper_raw_stream"):
        cfg = replace(cfg, tts_piper_raw_stream=mode == "raw")
    model_info = cfg.tts_piper_model.stat()
    output.mkdir(parents=True, exist_ok=False)
    adapter = TTSAdapter(cfg)
    engine = adapter.for_streaming() if mode != "one-shot" else adapter
    rows = []
    warmup_ms = None
    warmup_success = None
    try:
        if warmup:
            warmup_started = time.perf_counter()
            warmup_success = bool(engine.warmup())
            warmup_ms = round((time.perf_counter() - warmup_started) * 1000, 3)
        for ordinal, text in enumerate(PUBLIC_TEXTS, start=1):
            path = output / f"public-{ordinal}.wav"
            started = time.perf_counter()
            blocks = 0
            if mode == "raw":
                with closing(engine.synthesize_raw_stream(text)) as stream:
                    first = next(stream)
                    first_pcm_ms = _elapsed(started)
                    parts = [first.pcm16]
                    parts.extend(chunk.pcm16 for chunk in stream)
                    blocks = len(parts)
                pcm_complete_ms = _elapsed(started)
                with wave.open(str(path), "wb") as audio:
                    audio.setparams((first.channels, 2, first.sample_rate, 0, "NONE", ""))
                    audio.writeframes(b"".join(parts))
            else:
                engine.synthesize(text, path)
                # A WAV backend exposes its first usable audio only upon return.
                first_pcm_ms = pcm_complete_ms = _elapsed(started)
            elapsed = _elapsed(started)
            with wave.open(str(path), "rb") as audio:
                frames = audio.getnframes()
                rate = audio.getframerate()
                payload = audio.readframes(frames)
                expected = frames * audio.getnchannels() * audio.getsampwidth()
                if frames <= 0 or rate <= 0 or len(payload) != expected:
                    raise ValueError("benchmark generated incomplete audio")
                duration = frames / rate
            rows.append(dict(ordinal=ordinal, synthesis_ms=elapsed, audio_seconds=round(duration, 3),
                             first_available_ms=first_pcm_ms, pcm_complete_ms=pcm_complete_ms,
                             raw_blocks=blocks, frames=frames, sample_rate=rate))
    finally:
        engine.close()
    result = {
        "mode": mode,
        "measurement": "real_piper_synthesis_only",
        "microphone": False,
        "playback": False,
        "subjective_listening_verified": False,
        "corpus_sha256": hashlib.sha256("\n".join(PUBLIC_TEXTS).encode("utf-8")).hexdigest(),
        "warmup_requested": warmup,
        "warmup_ms": warmup_ms,
        "warmup_success": warmup_success,
        "startup_plus_first_synthesis_ms": round((warmup_ms or 0) + rows[0]["synthesis_ms"], 3),
        "model_bytes": model_info.st_size,
        "model_mtime_ns": model_info.st_mtime_ns,
        "python": sys.version.split()[0],
        "rows": rows,
        "first_observed_ms": rows[0]["synthesis_ms"],
        "subsequent_median_ms": statistics.median(row["synthesis_ms"] for row in rows[1:]),
        "total_synthesis_ms": round(sum(row["synthesis_ms"] for row in rows), 3),
    }
    (output / "timings.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def _loopback(ttl: float, rounds: int) -> dict:
    """Synthetic Ollama transport, including the catalogue and NDJSON parser."""
    from srtp_voice.llm import StrategyGenerator
    from srtp_voice.types import EmotionResult

    gets = 0
    records = [
        (json.dumps({"message": {"content": word}, "done": False}, ensure_ascii=False) + "\n").encode()
        for word in PUBLIC_TEXTS[0]
    ] + [b'{"done":true}\n']

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, *args):
            pass

        def do_GET(self):
            nonlocal gets
            gets += 1
            time.sleep(0.002)
            data = b'{"models":[{"name":"loopback"}]}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"".join(
                b"%x\r\n%s\r\n" % (len(record), record) for record in records
            ) + b"0\r\n\r\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        base = f"http://127.0.0.1:{server.server_port}"
        cfg = AppConfig(llm_model="loopback", llm_ollama_base_url=base,
                        llm_ollama_chat_url=base + "/api/chat", llm_timeout_seconds=3)
        if ttl:
            cfg.stream_llm_precheck_ttl_seconds = ttl
        generator = StrategyGenerator(cfg)
        generator.enable_http_reuse()
        # Isolate this local probe from system proxy settings and credentials.
        client, leased = generator._acquire_http_client()
        client._session.trust_env = False
        generator._release_http_client(leased)
        emotion = EmotionResult("neutral", 0.2, 0.8, {})
        rows = []
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            for _ in range(rounds):
                start = time.perf_counter()
                response = generator.generate_stream("推荐凉菜", emotion, [])
                first = next(response)
                first_ms = _elapsed(start)
                if first.text + "".join(item.text for item in response) != PUBLIC_TEXTS[0]:
                    raise ValueError("unexpected loopback text")
                rows.append({"ttft_ms": first_ms, "total_ms": _elapsed(start)})
        finally:
            generator.close()
            server.shutdown()
            thread.join()
    return {"ttl_seconds": ttl, "tags_delay_ms": 2, "tags_requests": gets, "rows": rows}


def _elapsed(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 3)


def _ser_overlap(tone: Path) -> list[dict]:
    """Real capture/finalization logic with synthetic input and a 50 ms ASR stand-in."""
    from types import SimpleNamespace

    from srtp_voice.ser import SpeechEmotionRecognizer
    from srtp_voice.streaming import StreamEventType
    from srtp_voice.streaming_runtime import TurnHandle, capture_with_ser

    with wave.open(str(tone), "rb") as wav:
        frames = list(iter(lambda: wav.readframes(320), b"")) + [bytes(640)] * 2

    class Input:
        def __init__(self, **options):
            self.send = options["callback"]

        def start(self):
            for frame in frames:
                self.send(frame, 320, {}, SimpleNamespace(input_overflow=False))

        def stop(self):
            pass

        def close(self):
            pass

    def decode(pcm, *, sample_rate):
        if pcm != b"".join(frames) or sample_rate != 16000:
            raise ValueError("unexpected ASR input")
        time.sleep(0.05)
        return PUBLIC_TEXTS[0]

    def emit(handle, kind, payload=None):
        if kind in (StreamEventType.VAD_STOPPED, StreamEventType.ASR_FINAL):
            marks[kind] = time.perf_counter()

    cfg = AppConfig(output_dir=tone.parent, frame_ms=20, min_speech_ms=20, silence_ms=40,
                    vad_calibration_ms=0, stream_audio_queue_size=256, stream_asr_partials_enabled=False)
    ser = SpeechEmotionRecognizer(cfg)
    expected = None
    rows = []
    for pair in range(10):
        for parallel in ((False, True) if pair % 2 == 0 else (True, False)):
            marks = {}
            cfg.stream_parallel_ser = parallel
            handle = TurnHandle("probe", threading.Event())
            path = tone.parent / f"synthetic-{pair}-{int(parallel)}.wav"
            text, pending = capture_with_ser(
                cfg, SimpleNamespace(transcribe_pcm16=decode), SimpleNamespace(emit=emit),
                handle, path, ser, sounddevice_module=SimpleNamespace(RawInputStream=Input),
            )
            emotion = pending.result() if pending is not None else ser.predict(path)
            end = time.perf_counter()
            if text != PUBLIC_TEXTS[0] or (expected is not None and expected != emotion):
                raise ValueError("serial and parallel result mismatch")
            expected = emotion
            start, final = marks[StreamEventType.VAD_STOPPED], marks[StreamEventType.ASR_FINAL]
            rows.append(dict(pair=pair, parallel=parallel, asr_final_ms=round((final - start) * 1000, 3),
                             after_final_to_ser_ms=round((end - final) * 1000, 3),
                             endpoint_to_ser_ms=round((end - start) * 1000, 3)))
    return rows


def micro_benchmark(output: Path) -> dict:
    from srtp_voice.audio_io import make_dummy_wav
    from srtp_voice.llm import StrategyGenerator
    from srtp_voice.piper_session import PersistentPiperSession
    from srtp_voice.prosody import extract_prosody_features
    from srtp_voice.vad import frame_rms

    output.mkdir(parents=True, exist_ok=False)
    tone = output / "tone.wav"
    make_dummy_wav(tone, seconds=3, sample_rate=16000)
    with wave.open(str(tone), "rb") as audio:
        frame = audio.readframes(512)
    prefix = "测试回声前缀" * 256
    session = PersistentPiperSession(AppConfig())
    rows = []
    for _ in range(12):
        start = time.perf_counter()
        features = extract_prosody_features(tone)
        prosody_ms = _elapsed(start)
        start = time.perf_counter()
        for _ in range(1000):
            frame_rms(frame)
        vad_ms = _elapsed(start)
        start = time.perf_counter()
        reply = list(StrategyGenerator._validated_stream_reply(prefix + "甲", iter(prefix + "乙")))
        if reply != [prefix + "乙"]:
            raise ValueError("echo prefix mismatch")
        echo_ms = _elapsed(start)
        start = time.perf_counter()
        if session._await_complete_wav(tone, time.monotonic() + 2) != (48000, 16000):
            raise ValueError("unexpected WAV frames or rate")
        rows.append(dict(prosody_ms=prosody_ms, vad_1000_ms=vad_ms, echo_ms=echo_ms,
                         complete_wav_check_ms=_elapsed(start)))
    # This same script can run against the previous srtp_voice source tree.
    ttls = (0, 30) if hasattr(AppConfig, "stream_llm_precheck_ttl_seconds") else (0,)
    result = dict(python=sys.version.split()[0], offline=rows, features=features.to_dict(),
                  synthetic_asr_50ms=_ser_overlap(tone) if hasattr(AppConfig, "stream_parallel_ser") else [],
                  loopback=[_loopback(ttl, 30) for ttl in ttls])
    (output / "timings.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("one-shot", "persistent", "raw", "micro"), required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument(
        "--warmup",
        action="store_true",
        help="persistent mode only: warm the session before the timed corpus",
    )
    args = parser.parse_args(argv)
    if args.warmup and args.mode != "persistent":
        parser.error("--warmup requires --mode persistent")
    output = new_output_directory(args.output)
    result = (micro_benchmark(output) if args.mode == "micro" else
              benchmark(AppConfig.from_env(), output, args.mode, warmup=args.warmup))
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
