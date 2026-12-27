"""Offline latency contracts. No model, microphone, speakers or external service required."""

from __future__ import annotations

import json
import math
import random
import struct
import sys
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

import main
from srtp_voice import config, llm, piper_session, prosody, streaming_runtime, vad
from srtp_voice.audio_io import write_pcm16_wav
from srtp_voice.config import AppConfig
from srtp_voice.llm import StrategyGenerator
from srtp_voice.piper_session import PersistentPiperSession, PiperSessionError, RawPiperStream
from srtp_voice.ser import SpeechEmotionRecognizer
from srtp_voice.streaming import StreamEventType as Event, TextChunk
from srtp_voice.streaming_runtime import StreamingResponseRuntime, TurnCancelledError, TurnHandle
from srtp_voice.streaming_tts import CancellableWavPlayer, IncrementalTTSPlayer
from srtp_voice.tts import TTSAdapter
from srtp_voice.types import EmotionResult

EMOTION = EmotionResult("neutral", 0.2, 0.8, {})
LINE = '{"message":{"content":"可以。"},"done":true}\n'.encode()


class Response:
    headers = {"Transfer-Encoding": "chunked"}
    text = ""
    status_code = 200

    def __init__(self, data=None):
        self.data = data
        self.closed = 0

    def close(self):
        self.closed += 1

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def json(self):
        return self.data

    def iter_content(self, chunk_size):
        assert chunk_size is None
        yield LINE[:LINE.index("可".encode()) + 1]
        yield LINE[LINE.index("可".encode()) + 1:]


@pytest.mark.parametrize("style", ["native", "legacy", "positional", "no_args", "length"])
def test_transport_framing_and_split_utf8(monkeypatch, style):
    response = Response()
    sizes = []

    def legacy(chunk_size):
        sizes.append(chunk_size)
        assert chunk_size == 1
        yield LINE

    if style == "legacy":
        response.iter_content = legacy
    if style == "positional":
        response.iter_content = lambda n, /: iter([LINE])
    if style == "no_args":
        response.iter_content = lambda: iter([LINE])
    if style == "length":
        response.headers = {"Content-Length": "4096"}
        response.raw = SimpleNamespace(read1=Mock(side_effect=[LINE, AssertionError("waited for EOF")]))
    monkeypatch.setattr(requests, "post", lambda *a, **k: response)
    assert list(StrategyGenerator(AppConfig())._request_ollama_text_stream(requests, [])) == ["可以。"]
    if style == "legacy":
        assert sizes == [None, 1]
    assert response.closed == 1


def test_no_transport_restart_after_consumption(monkeypatch):
    response = Response()
    sizes = []

    def broken(chunk_size):
        sizes.append(chunk_size)
        yield b'{"message":{"content":"reply"}}\n'
        raise TypeError("read failure")

    response.iter_content = broken
    monkeypatch.setattr(requests, "post", lambda *a, **k: response)
    reader = StrategyGenerator(AppConfig())._request_ollama_text_stream(requests, [])
    assert next(reader) == "reply"
    with pytest.raises(TypeError, match="read failure"):
        next(reader)
    assert sizes == [None] and response.closed == 1


@pytest.mark.parametrize("question,answer,expected", [
    ("甲，乙", " 甲，乙。", None), ("ß A？", "s S\ta!", None),
    ("甲乙", "甲，丙丁", ["甲，丙", "丁"]), ("甲乙", "甲", ["甲"]),
    ("请原样重复你好", "请原样重复你好", list("请原样重复你好")),
    ("!!!", "？！", ["？！"]), ("x"*4000, "x"*4000 + "。呀", ["x"*4000 + "。呀"]),
])
def test_echo_normalization_and_first_divergence(question, answer, expected):
    reply = StrategyGenerator._validated_stream_reply(question, iter(answer))
    if expected is None:
        with pytest.raises(llm._EchoOnlyStreamError):
            next(reply)
    else:
        assert list(reply) == expected


@pytest.mark.parametrize("failure", ["404", "connection", "timeout"])
def test_precheck_ttl_expiry_configuration_and_invalidation(monkeypatch, failure):
    now = [1.0]
    cfg = AppConfig(stream_llm_precheck_ttl_seconds=10)
    generator = StrategyGenerator(cfg)
    monkeypatch.setattr(llm, "monotonic", lambda: now[0])
    checks = []

    def tags(url, **kwargs):
        checks.append((url, cfg.llm_model))
        return Response({"models": [{"name": cfg.llm_model}]})

    monkeypatch.setattr(requests, "get", tags)
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: Response())

    def run():
        return list(generator.generate_stream("问题", EMOTION, []))

    run()
    now[0] = 10.99
    run()
    assert len(checks) == 1
    now[0] = 11
    run()
    cfg.llm_model = "changed"
    run()
    cfg.llm_ollama_base_url = "http://localhost:18080"
    cfg.llm_ollama_chat_url = cfg.llm_ollama_base_url + "/api/chat"
    run()
    assert len(checks) == 4

    def fail(*args, **kwargs):
        if failure == "404":
            response = Response()
            response.status_code = 404
            return response
        raise requests.ConnectionError() if failure == "connection" else requests.Timeout()

    monkeypatch.setattr(requests, "post", fail)
    with pytest.raises(RuntimeError, match="404|Cannot connect|timed out"):
        run()
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: Response())
    run()
    assert len(checks) == 5
    cfg.stream_llm_precheck_ttl_seconds = 0
    run()
    run()
    assert len(checks) == 7


def test_failed_catalogue_never_cached(monkeypatch):
    get = Mock(return_value=Response({"models": []}))
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "post", Mock(side_effect=AssertionError("unexpected chat")))
    generator = StrategyGenerator(AppConfig(stream_llm_precheck_ttl_seconds=90))
    for _ in range(2):
        with pytest.raises(RuntimeError, match="not installed"):
            list(generator.generate_stream("问题", EMOTION, []))
    assert get.call_count == 2


@pytest.mark.parametrize("name", ["STREAM_LLM_WARMUP", "STREAM_PARALLEL_SER", "LLM_OLLAMA_THINK",
                                  "TTS_PIPER_RAW_STREAM"])
def test_new_switches_strict(monkeypatch, name):
    monkeypatch.setattr(config, "load_dotenv", None)
    monkeypatch.setenv(name, "maybe")
    with pytest.raises(ValueError, match=name):
        AppConfig.from_env()


@pytest.mark.parametrize("think,expected", [("false", False), ("0", False), ("yes", True)])
def test_opt_in_defaults_and_payload(monkeypatch, think, expected):
    cfg = AppConfig()
    assert cfg.stream_parallel_ser and cfg.stream_llm_precheck_ttl_seconds == 0
    assert not cfg.stream_llm_warmup and not cfg.tts_piper_raw_stream
    payload = StrategyGenerator(cfg)._ollama_payload([], stream=True)
    assert set(payload) == {"model", "messages", "stream", "options"}
    monkeypatch.setattr(config, "load_dotenv", None)
    monkeypatch.setenv("LLM_OLLAMA_THINK", think)
    monkeypatch.setenv("LLM_OLLAMA_KEEP_ALIVE", " 10m ")
    monkeypatch.setenv("STREAM_LLM_PRECHECK_TTL_SECONDS", "20.5")
    monkeypatch.setenv("STREAM_PARALLEL_SER", "0")
    monkeypatch.setenv("STREAM_LLM_WARMUP", "on")
    monkeypatch.setenv("TTS_PIPER_RAW_STREAM", "true")
    cfg = AppConfig.from_env()
    assert cfg.stream_llm_precheck_ttl_seconds == 20.5 and not cfg.stream_parallel_ser
    assert cfg.stream_llm_warmup and cfg.tts_piper_raw_stream
    for streaming in (True, False):
        payload = StrategyGenerator(cfg)._ollama_payload([], stream=streaming)
        assert payload["think"] is expected and payload["keep_alive"] == "10m"


@pytest.mark.parametrize("failed", [True, False])
def test_llm_startup_preloads_once_without_turns(monkeypatch, tmp_path, capsys, failed):
    cfg = AppConfig(stream_llm_warmup=True, llm_ollama_keep_alive="10m", output_dir=tmp_path)
    monkeypatch.setattr(main.AppConfig, "from_env", lambda: cfg)
    monkeypatch.setattr(main, "parse_args", lambda: SimpleNamespace(
        streaming=True, mode="console", text="公开测试", no_play=True, continuous=False,
    ))
    calls = []
    response = Response({"done": True, "done_reason": "load"})

    def post(self, url, json, timeout):
        calls.append("warmup")
        assert json["messages"] == [] and json["stream"] is False
        assert json["keep_alive"] == "10m" and 0 < timeout <= 5
        if failed:
            raise requests.Timeout("private detail")
        return response

    def turn(runtime, **kwargs):
        assert runtime.controller.history == ()
        calls.append("listening")

    monkeypatch.setattr(requests.Session, "post", post)
    monkeypatch.setattr(main, "run_one_streaming_turn", turn)
    main.main()
    assert calls == ["warmup", "listening"]
    assert response.closed == int(not failed)
    output = capsys.readouterr().out
    assert "private detail" not in output
    assert ("Timeout" if failed else "warmup=ok") in output
    assert not list(tmp_path.iterdir())


def test_warmup_disabled_non_ollama_and_active_turn(tmp_path):
    fake = Mock()
    main._maybe_warmup_streaming(AppConfig(), fake)
    main._maybe_warmup_streaming(AppConfig(stream_llm_warmup=True, llm_backend="mock"), fake)
    fake.warmup_llm.assert_not_called()
    cfg = AppConfig()
    runtime = StreamingResponseRuntime(cfg, fake, TTSAdapter(cfg), temp_parent=tmp_path)
    try:
        runtime.begin_turn()
        with pytest.raises(RuntimeError, match="idle"):
            runtime.warmup_llm()
    finally:
        runtime.close()
    fake.warmup.assert_not_called()


def _capture(tmp_path, predict, decode, *, parallel=True, backend="heuristic", on_event=None):
    class Input:
        def __init__(self, **kw):
            self.callback = kw["callback"]

        def start(self):
            for sample in (1000, 2300, 0, 0):
                self.callback(struct.pack("<h", sample) * 160, 160, {}, SimpleNamespace(input_overflow=False))

        def stop(self):
            pass

        def close(self):
            pass

    def emit(handle, event, payload=None):
        events.append(event)
        if on_event:
            on_event(handle, event)

    cfg = AppConfig(output_dir=tmp_path, frame_ms=10, min_speech_ms=10, silence_ms=20,
                    vad_calibration_ms=0, stream_asr_partials_enabled=False,
                    stream_parallel_ser=parallel, ser_backend=backend)
    handle = TurnHandle("audio", threading.Event())
    path = tmp_path / "input.wav"
    events = []
    ser = SimpleNamespace(predict=predict, last_fused_result=None)
    try:
        text, future = streaming_runtime.capture_with_ser(
            cfg, SimpleNamespace(transcribe_pcm16=decode), SimpleNamespace(emit=emit), handle, path, ser,
            sounddevice_module=SimpleNamespace(RawInputStream=Input),
        )
    finally:
        assert not any(t.name.startswith("srtp-streaming-ser") for t in threading.enumerate())
    assert events[-2:] == [Event.VAD_STOPPED, Event.ASR_FINAL]
    assert events.count(Event.ASR_FINAL) == 1
    emotion = None
    if text.strip():
        emotion = future.result() if future is not None else predict(path)
    else:
        assert future is None
    return emotion, events


@pytest.mark.parametrize("parallel,backend,overlap", [
    (True, "heuristic", True), (False, "heuristic", False), (True, "sensevoice", False)
])
def test_ser_overlap_gate_order_and_full_audio(tmp_path, parallel, backend, overlap):
    ser = SpeechEmotionRecognizer(AppConfig())
    started = threading.Event()
    final_seen = threading.Event()
    calls = []

    def predict(path):
        with wave.open(str(path), "rb") as wav:
            assert wav.getnframes() == 640
        calls.append(threading.current_thread())
        started.set()
        # A misplaced wait preceding ASR_FINAL will fail this handshake.
        assert final_seen.wait(2)
        return ser.predict(path)

    def decode(pcm, sample_rate):
        assert len(pcm) == 1280 and sample_rate == 16000
        if overlap:
            assert started.wait(2)
        else:
            assert not started.is_set()
        return "完整句子"

    def event(handle, kind):
        if kind is Event.ASR_FINAL:
            final_seen.set()

    result, _ = _capture(tmp_path, predict, decode, parallel=parallel, backend=backend, on_event=event)
    assert result == ser.predict(tmp_path / "input.wav")
    assert len(calls) == 1
    assert (calls[0] is not threading.current_thread()) == overlap


@pytest.mark.parametrize("case", ["empty", "cancel", "asr_failure", "ser_failure"])
def test_speculative_ser_discard_errors_and_join(tmp_path, case):
    ran = threading.Event()

    def predict(path):
        ran.set()
        raise ValueError("SER failure")

    def decode(*args, **kwargs):
        assert ran.wait(2)
        if case == "asr_failure":
            raise RuntimeError("ASR failure")
        return " " if case == "empty" else "识别成功"

    def event(handle, kind):
        if case == "cancel" and kind is Event.ASR_FINAL:
            handle.cancelled.set()

    if case == "empty":
        assert _capture(tmp_path, predict, decode, on_event=event)[0] is None
    else:
        exception, match = {
            "cancel": (TurnCancelledError, "cancelled"),
            "asr_failure": (RuntimeError, "ASR failure"),
            "ser_failure": (ValueError, "SER failure"),
        }[case]
        with pytest.raises(exception, match=match):
            _capture(tmp_path, predict, decode, on_event=event)


@pytest.mark.parametrize("rate", [8000, 16000, 22050, 44100])
def test_prosody_and_vad_match_reference(tmp_path, monkeypatch, rate):
    rng = random.Random(rate)
    samples = [int(10000 * math.sin(2 * math.pi * 180 * i / rate)) + rng.randrange(-40, 40)
               for i in range(rate // 2 + 17)] + [32767, -32768] + [0] * 1000
    pcm = struct.pack(f"<{len(samples)}h", *samples)
    path = tmp_path / "reference.wav"
    write_pcm16_wav(path, pcm, rate)
    measured = prosody.extract_prosody_features(path)

    def reference_rms(values):
        return math.sqrt(sum(v*v for v in values)/len(values))/32768 if values else 0.0

    def reference_corr(values, lag):
        left, right = values[:-lag], values[lag:]
        den = math.sqrt(sum(v*v for v in left) * sum(v*v for v in right))
        return sum(a*b for a, b in zip(left, right))/den if den > 1e-12 else 0.0

    for values in ([], samples, [32767, -32768], [0] * 160):
        assert vad.pcm16_rms(values) == reference_rms(values)
    assert vad.frame_rms(pcm) == reference_rms(samples)
    monkeypatch.setattr(prosody, "_normalized_autocorrelation", reference_corr)
    monkeypatch.setattr(prosody, "pcm16_rms", reference_rms)
    assert measured == prosody.extract_prosody_features(path)


@pytest.mark.parametrize("scenario", ["complete", "slow", "truncated", "partial_frame", "short_data", "wrong_riff"])
def test_wav_polling_checks_lengths_and_validates_once(tmp_path, monkeypatch, scenario):
    path = tmp_path / "probe.wav"
    write_pcm16_wav(path, b"\x11\x00" * 800)
    complete = path.read_bytes()
    if scenario in ("slow", "truncated"):
        path.write_bytes(complete[:-20])
    elif scenario == "partial_frame":
        path.write_bytes(complete[:40] + struct.pack("<I", 1599) + complete[44:])
    elif scenario == "short_data":
        path.write_bytes(complete[:40] + struct.pack("<I", 1598) + complete[44:])
    elif scenario == "wrong_riff":
        path.write_bytes(complete[:4] + struct.pack("<I", len(complete)) + complete[8:])
    elapsed = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        elapsed[0] += seconds
        if scenario == "slow" and len(sleeps) == 4:
            path.write_bytes(complete)

    validate = Mock(wraps=piper_session._validate_wav)
    monkeypatch.setattr(piper_session, "_validate_wav", validate)
    monkeypatch.setattr(piper_session, "time", SimpleNamespace(monotonic=lambda: elapsed[0], sleep=sleep))
    session = PersistentPiperSession(AppConfig())
    if scenario in ("slow", "complete"):
        assert session._await_complete_wav(path, 0.1) == (800, 16000)
        validate.assert_called_once_with(path)
        if scenario == "complete":
            assert elapsed[0] < 0.01
        else:
            assert sleeps[:4] == [0.002, 0.004, 0.008, 0.016]
    else:
        with pytest.raises(PiperSessionError, match="incomplete"):
            session._await_complete_wav(path, 0.1)
        validate.assert_not_called()
    assert max(sleeps) <= 0.02


def _output(monkeypatch, write):
    calls = []

    class Device:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            calls.append("closed")

        def abort(self):
            calls.append("aborted")

        def write(self, data):
            write(bytes(data))

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(RawOutputStream=Device))
    monkeypatch.setitem(sys.modules, "soundfile", SimpleNamespace(read=Mock(side_effect=AssertionError("disk read"))))
    return calls


def test_pcm_playback_cancellation_and_reset(monkeypatch):
    player = CancellableWavPlayer()
    packets = []

    def write(data):
        packets.append(data)
        if len(packets) == 1:
            player.stop()

    calls = _output(monkeypatch, write)
    player.stop()
    player.play_pcm16(bytes(64), 8000)
    assert not calls
    player.play_pcm16(bytes(4000), 8000, 2)
    assert calls[0]["channels"] == 2 and calls[0]["dtype"] == "int16"
    assert len(packets) == 1 and len(packets[0]) < 4000
    assert calls[1:] == ["aborted", "closed"]
    player.clear_stop_request()
    player.play_pcm16(b"\x11\x00", 8000)
    assert packets[1:] == [b"\x11\x00"]
    with pytest.raises(ValueError):
        player.play_pcm16(b"?", 8000)


@pytest.mark.parametrize("custom", [False, True])
def test_default_pcm_and_custom_path_contract(monkeypatch, tmp_path, custom):
    pcm = b"\x02\x00" * 1000
    received = []
    devices = _output(monkeypatch, received.append)

    def play(path):
        assert isinstance(path, Path)
        with wave.open(str(path), "rb") as audio:
            received.append(audio.readframes(audio.getnframes()))

    def ready(result):
        if not custom:
            result.wav_path.unlink()  # force a failure on any second disk read

    engine = SimpleNamespace(synthesize=lambda text, path: write_pcm16_wav(path, pcm))
    player = IncrementalTTSPlayer(engine, temp_parent=tmp_path, player=play if custom else None,
                                  on_audio_ready=ready)
    player.start()
    try:
        player.submit(TextChunk("test", turn_id="test"))
        player.join()
        assert not player.failures
        assert b"".join(received) == pcm
        assert bool(devices) is not custom
    finally:
        player.close()


_FAKE_PIPER = r"""
import json, sys, time
from pathlib import Path
assert "--output_raw" in sys.argv and "--json-input" in sys.argv
assert "--output_file" not in sys.argv
request = json.loads(sys.stdin.buffer.readline())
assert request["text"] and "output_file" not in request
mode = sys.argv[1]
gate = Path(sys.argv[2])
if mode == "fail":
    sys.exit(7)
if mode == "empty":
    sys.exit(0)
if mode == "silent":
    time.sleep(15)
sys.stdout.buffer.write(b"\x11\x00"*320 + b"\x22")
sys.stdout.buffer.flush()
if mode == "odd":
    sys.exit(0)
if mode == "gate":
    expiry = time.monotonic() + 6
    while not gate.exists():
        if time.monotonic() >= expiry:
            sys.exit(8)
        time.sleep(0.005)
sys.stdout.buffer.write(b"\x00" + b"\x22\x00"*159)
sys.stdout.buffer.flush()
"""
FIRST = b"\x11\x00"*320
PCM = FIRST + b"\x22\x00"*160


def _raw_engine(tmp_path, monkeypatch, mode="ok", *, timeout=10):
    script = tmp_path / "fake.py"
    script.write_text(_FAKE_PIPER, encoding="utf-8")
    model = tmp_path / "public.onnx"
    model.touch()
    gate = tmp_path / "continue"
    Path(str(model) + ".json").write_text('{"audio":{"sample_rate":16000}}', encoding="utf-8")
    cfg = AppConfig(tts_backend="piper", tts_piper_model=model, tts_piper_raw_stream=True,
                    tts_piper_timeout_seconds=timeout, output_dir=tmp_path,
                    stream_sentence_min_chars=1, llm_backend="mock")
    original = piper_session.build_piper_command
    prefix = [sys.executable, str(script), mode, str(gate)]
    monkeypatch.setattr(piper_session, "build_piper_command",
                        lambda cfg, **kw: original(cfg, command_prefix=prefix))
    processes = []
    popen = piper_session.subprocess.Popen

    def launch(*args, **kwargs):
        proc = popen(*args, **kwargs)
        processes.append(proc)
        return proc

    monkeypatch.setattr(piper_session.subprocess, "Popen", launch)
    return cfg, TTSAdapter(cfg), processes, gate


def _reaped(processes):
    assert processes
    for process in processes:
        assert process.poll() is not None
        assert process.stdin.closed and process.stdout.closed


@pytest.mark.parametrize("mode,error", [
    ("empty", "empty"), ("odd", "incomplete"), ("fail", "code 7"), ("silent", "timed out")
])
def test_raw_failures_reaped(tmp_path, monkeypatch, mode, error):
    _, adapter, processes, _ = _raw_engine(tmp_path, monkeypatch, mode, timeout=1)
    with pytest.raises(PiperSessionError, match=error):
        list(adapter.synthesize_stream("公开测试"))
    _reaped(processes)


def test_raw_rate_defaults_and_early_close(tmp_path, monkeypatch):
    cfg, adapter, processes, _ = _raw_engine(tmp_path, monkeypatch, "gate")
    assert adapter.supports_streaming()
    streaming = adapter.for_streaming()
    assert not streaming.has_persistent_session() and not streaming.warmup()
    Path(str(cfg.tts_piper_model) + ".json").unlink()
    stream = streaming.synthesize_raw_stream("逐块读取")
    try:
        first = next(stream)
        assert first.sample_rate == 22050 and first.pcm16 == FIRST
        assert processes[0].poll() is None
    finally:
        stream.close()
    _reaped(processes)
    cfg.tts_piper_config = tmp_path / "override.json"
    cfg.tts_piper_config.write_text('{"audio":{"sample_rate":0}}', encoding="utf-8")
    with pytest.raises(ValueError, match="sample_rate"):
        next(RawPiperStream(cfg, "测试"))
    assert len(processes) == 1


def test_cancel_paused_raw_iterator_without_another_read(tmp_path, monkeypatch):
    _, adapter, processes, _ = _raw_engine(tmp_path, monkeypatch, "gate")
    stream = adapter.synthesize_raw_stream("取消")
    try:
        assert next(stream).pcm16 == FIRST
        stream.cancel()
        _reaped(processes)
        assert list(stream) == []
    finally:
        stream.close()


@pytest.mark.parametrize("cancel", ["turn", "shutdown"])
def test_raw_cancel_reaps_blocked_reader_and_never_archives(tmp_path, monkeypatch, cancel):
    _, adapter, processes, gate = _raw_engine(tmp_path, monkeypatch, "gate")
    byte_seen = threading.Event()
    ready = []
    worker = IncrementalTTSPlayer(
        adapter, temp_parent=tmp_path, playback_enabled=False,
        on_first_audio_byte=lambda *a: byte_seen.set(), on_audio_ready=ready.append,
    )
    worker.start()
    try:
        worker.submit(TextChunk("等待第二块", turn_id="turn"))
        assert byte_seen.wait(3)
        assert not ready and processes[0].poll() is None
        start = time.monotonic()
        if cancel == "turn":
            worker.cancel_turn("turn")
            worker.join()
        else:
            worker.close(drain=False, timeout=3)
        assert time.monotonic() - start < 3
        _reaped(processes)
        assert not ready and not worker.failures
        if cancel == "turn":
            gate.touch()
            worker.submit(TextChunk("下一轮", turn_id="fresh"))
            worker.join()
            assert [(item.turn_id, item.audio.pcm16) for item in ready] == [("fresh", PCM)]
    finally:
        gate.touch(exist_ok=True)
        worker.close(drain=False)
    _reaped(processes)


def test_cancel_during_live_write_stops_output_and_blocked_child(tmp_path, monkeypatch):
    _, adapter, processes, gate = _raw_engine(tmp_path, monkeypatch, "gate")
    writing = threading.Event()
    aborted = threading.Event()
    callbacks = []

    def write(data):
        writing.set()
        assert aborted.wait(3)

    _output(monkeypatch, write)
    monkeypatch.setattr(sys.modules["sounddevice"].RawOutputStream, "abort", lambda self: aborted.set())
    worker = IncrementalTTSPlayer(
        adapter, temp_parent=tmp_path, on_audio_ready=callbacks.append,
        on_playback_started=callbacks.append, on_playback_finished=callbacks.append,
    )
    worker.start()
    try:
        worker.submit(TextChunk("中途取消", turn_id="cancel"))
        assert writing.wait(3)
        worker.cancel_turn("cancel")
        worker.join()
        assert aborted.is_set() and not callbacks and not worker.failures
        _reaped(processes)
    finally:
        aborted.set()
        gate.touch(exist_ok=True)
        worker.close(drain=False)


@pytest.mark.parametrize("play", ["live", "custom", "disabled"])
def test_raw_first_byte_live_output_complete_wave_lips_and_serial(tmp_path, monkeypatch, play):
    cfg, adapter, processes, gate = _raw_engine(tmp_path, monkeypatch, "gate")
    played = []
    events = []
    observed = []

    def emit(event):
        events.append(event.event_type)
        if event.event_type is Event.FIRST_AUDIO_BYTE:
            observed.append((event.payload["pcm_bytes"], processes[0].poll()))
            if play != "live":
                gate.touch()

    def write(data):
        played.append(data)
        if not gate.exists():
            # The child cannot finish until its first samples reach the output.
            assert Event.FIRST_AUDIO_BYTE in events and Event.AUDIO_CHUNK_READY not in events
            gate.touch()

    def custom(path):
        with wave.open(str(path), "rb") as wav:
            played.append(wav.readframes(wav.getnframes()))

    _output(monkeypatch, write)
    generator = StrategyGenerator(cfg)
    generator.generate_stream = lambda *args, **kwargs: iter([TextChunk("先看第一句。再看第二句。", is_final=True)])
    runtime = StreamingResponseRuntime(
        cfg, generator, adapter, playback_enabled=play != "disabled", temp_parent=tmp_path,
        player=custom if play == "custom" else None, event_sink=emit,
    )
    path = tmp_path / "reply.wav"
    try:
        result = runtime.run_response(runtime.begin_turn(), user_text="问题", emotion=EMOTION,
                                      history=[], reply_audio=path)
    finally:
        gate.touch(exist_ok=True)
        runtime.close()
    assert result.audio_chunks == 2 and observed == [(len(FIRST), None)]
    _reaped(processes)
    assert len(processes) == 2
    assert events.count(Event.AUDIO_CHUNK_READY) == 2
    assert events.index(Event.FIRST_AUDIO_BYTE) < events.index(Event.AUDIO_CHUNK_READY)
    if play == "live":
        assert events.index(Event.PLAYBACK_STARTED) < events.index(Event.AUDIO_CHUNK_READY)
    if play == "disabled":
        assert Event.PLAYBACK_STARTED not in events and not played
    else:
        assert events.count(Event.PLAYBACK_STARTED) == events.count(Event.PLAYBACK_FINISHED) == 2
        assert b"".join(played) == PCM * 2
    delays = result.latency.latencies_ms
    assert 0 <= delays["tts_first_byte_ms"] <= delays["tts_first_chunk_ms"]
    with wave.open(str(path), "rb") as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (16000, 1, 2)
        assert wav.readframes(wav.getnframes()) == PCM * 2
    packet = tmp_path / "serial_packet.json"
    main._save_action(result.strategy, result.lip_sync, tmp_path / "action.json", packet)
    lips = json.loads(packet.read_text(encoding="utf-8"))["lip_sync"]
    assert {frame["chunk_sequence"] for frame in lips["frames"]} == {0, 1}
    assert all(frame["turn_id"] == result.turn_id for frame in lips["frames"])
