"""Offline checks for the V2.0 audit. No model, server, or audio hardware."""

import io
import json
import struct
import sys
import urllib.error
import wave
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from srtp_voice import audio_io, lip_sync, prosody
from srtp_voice.config import AppConfig
from srtp_voice.llm import LLMResponseError, StrategyGenerator
from srtp_voice.piper_session import PersistentPiperSession, PiperSessionError, build_piper_command
from srtp_voice.streaming import AudioChunk, StreamEventType, TextChunk
from srtp_voice.streaming_asr import MicrophoneFrameStream
from srtp_voice.streaming_runtime import StreamingResponseRuntime
from srtp_voice.streaming_tts import IncrementalTTSPlayer
from srtp_voice.tts import TTSAdapter
from srtp_voice.types import EmotionResult
from tools import dsh_client, workbench_doctor, workbench_latency


def test_zero_pre_roll_keeps_trigger_frame(monkeypatch, tmp_path):
    cfg = AppConfig(sample_rate=1000, frame_ms=10, pre_roll_ms=0, vad_calibration_ms=0,
                    min_speech_ms=10, silence_ms=10, max_record_seconds=0.02)
    voice = struct.pack("<10h", *([1000] * 10))
    stream = Mock()
    stream.read.side_effect = [(voice, False), (bytes(20), False)]
    device = SimpleNamespace(RawInputStream=lambda **kwargs: nullcontext(stream))
    monkeypatch.setitem(sys.modules, "sounddevice", device)
    path = tmp_path / "speech.wav"
    audio_io.record_until_silence(path, cfg)
    assert audio_io.read_wav_pcm16_mono(path) == (1000, [1000] * 10 + [0] * 10)


def test_pcm_and_wav_lips_match_with_partial_final_frame(tmp_path):
    pcm = struct.pack("<6h", 1, 2, -1, -2, 8, 8)
    path = tmp_path / "stereo.wav"
    with wave.open(str(path), "wb") as out:
        out.setparams((2, 2, 1000, 0, "NONE", ""))
        out.writeframes(pcm)
    assert audio_io.read_wav_pcm16_mono(path) == (1000, [1, -1, 8])
    assert prosody._read_pcm16_mono(path) == (1000, [2, -2, 8])
    result = lip_sync.generate_lip_sync_from_pcm16(pcm, 1000, 2, 2, 0.0, 1.0)
    assert result == lip_sync.generate_lip_sync_from_wav(path, 2, 0.0, 1.0)
    assert result["frames"] == [{"t_ms": 0, "mouth_open": 0.125}, {"t_ms": 2, "mouth_open": 1.0}]


@pytest.mark.parametrize("flag", ["--output_file", "--output-dir", "-f", "--output-raw"])
def test_piper_rejects_attached_output_before_removing_wav(tmp_path, monkeypatch, flag):
    model = tmp_path / "voice.onnx"
    model.touch()
    cfg = AppConfig(tts_piper_exe=Path(sys.executable), tts_piper_model=model,
                    tts_piper_extra_args=f"{flag}=other.wav")
    dest = tmp_path / "old.wav"
    dest.write_bytes(b"keep")
    monkeypatch.setattr("srtp_voice.tts.subprocess.run", Mock(side_effect=AssertionError("unexpected launch")))
    with pytest.raises(PiperSessionError, match="output path controls"):
        build_piper_command(cfg)
    with pytest.raises(ValueError, match="output path controls"):
        TTSAdapter(cfg)._piper_tts("test", dest)
    assert dest.read_bytes() == b"keep"


@pytest.mark.parametrize("native", [True, False])
def test_invalid_chat_json_closes_response(native):
    response = Mock()
    response.json.side_effect = ValueError("private")
    client = SimpleNamespace(post=lambda *a, **kw: response)
    generator = StrategyGenerator(AppConfig())
    with pytest.raises(LLMResponseError, match="invalid") as error:
        if native:
            generator._request_ollama_content(client, [], structured_output=True)
        else:
            generator._request_local_openai_compatible_content(
                client, [], "local", "LM Studio", structured_output=True
            )
    assert "private" not in str(error.value)
    response.close.assert_called_once_with()


def test_failed_mic_start_releases_handle_and_allows_retry():
    device = Mock()
    broken, good = Mock(), Mock()
    broken.start.side_effect = RuntimeError("start failed")
    broken.close.side_effect = OSError("secondary cleanup error")
    device.RawInputStream.side_effect = [broken, good]
    mic = MicrophoneFrameStream(sounddevice_module=device)
    with pytest.raises(RuntimeError, match="start failed"):
        mic.start()
    broken.close.assert_called_once_with()
    with mic:
        good.start.assert_called_once_with()
    good.close.assert_called_once_with()


def test_mic_close_error_still_signals_consumers():
    device = Mock()
    device.RawInputStream.return_value.close.side_effect = OSError("close failed")
    mic = MicrophoneFrameStream(sounddevice_module=device)
    mic.start()
    with pytest.raises(OSError, match="close failed"):
        mic.stop()
    assert mic._stopped.is_set()
    assert not mic.frames.put(bytes(2))


def test_cancellation_during_ready_event_cannot_restore_private_audio(tmp_path):
    def cancel(event):
        if event.event_type == StreamEventType.AUDIO_CHUNK_READY:
            runtime.cancel_current()

    cfg = AppConfig(output_dir=tmp_path, llm_backend="mock")
    runtime = StreamingResponseRuntime(
        cfg, StrategyGenerator(cfg), TTSAdapter(cfg), event_sink=cancel,
        playback_enabled=False, temp_parent=tmp_path,
    )
    try:
        turn = runtime.begin_turn()
        runtime._on_audio_ready(SimpleNamespace(
            turn_id=turn.turn_id, sequence=0, audio=AudioChunk(bytes(2), 16000), lip_sync={},
        ))
        assert turn.cancelled.is_set()
        assert runtime._turn_media(turn.turn_id) == ([], [])
    finally:
        runtime.close()


def test_player_cleanup_failure_is_reported_and_worker_survives(tmp_path):
    player = Mock()
    player.clear_stop_request.side_effect = [RuntimeError("reset failed"), None, None]
    synth = Mock()
    synth.synthesize.side_effect = lambda text, path: audio_io.write_pcm16_wav(path, bytes(320))
    ready = []
    worker = IncrementalTTSPlayer(synth, player=player, temp_parent=tmp_path, on_audio_ready=ready.append)
    worker.start()
    try:
        for turn in ("one", "two"):
            assert worker.submit(TextChunk(text="你好。", turn_id=turn))
            worker.join()
            assert worker._play_thread.is_alive()
            assert not ready[-1].wav_path.exists()
        assert player.call_count == 2
        assert [(f.turn_id, str(f.error)) for f in worker.failures] == [("one", "reset failed")]
    finally:
        worker.close(drain=False)


def test_huge_emotion_values_cannot_overflow_normalization():
    large = 10**500
    result = EmotionResult("happy", large, -large, {"overflow": large, "valid": 1})
    assert (result.intensity, result.confidence, result.features) == (0.0, 0.0, {"valid": 1.0})


def test_output_directory_cannot_be_renamed_to_sibling(tmp_path):
    (tmp_path / "outputs").mkdir()
    with pytest.raises(workbench_latency.BaselineError, match="under outputs"):
        workbench_latency.resolve_output_path("outputs", root=tmp_path)


def test_untrusted_line_break_is_not_a_safe_label():
    with pytest.raises(workbench_latency.BaselineError):
        workbench_latency._validate_label("name\n")
    assert workbench_latency._safe_turn_id("name\n", 0) == ("turn-1", True)


def test_redirect_with_bad_port_rejected_and_error_body_closed():
    body = io.BytesIO()
    transport = Mock()
    transport.request.side_effect = urllib.error.HTTPError(
        "local", 303, "redirect", {"Location": "http://localhost:bad/"}, body
    )
    with pytest.raises(dsh_client.DshClientError, match="same-origin"):
        dsh_client.DshSession(transport=transport, prompt_token=lambda: "offline").authenticate()
    assert body.closed


def test_doctor_invalid_json_category_is_sanitized():
    exc = json.JSONDecodeError("private", "private", 0)
    assert workbench_doctor.safe_exception(exc) == "JSONDecodeError:invalid_payload"


def test_piper_reader_creation_failure_reaps_child(monkeypatch):
    process = Mock()
    monkeypatch.setattr("srtp_voice.piper_session.build_piper_command", lambda *a, **kw: ["fake"])
    monkeypatch.setattr("srtp_voice.piper_session.threading.Thread", Mock(side_effect=RuntimeError("reader")))
    session = PersistentPiperSession(AppConfig(), popen=lambda *a, **kw: process)
    try:
        with pytest.raises(RuntimeError, match="reader"):
            session.start()
        process.wait.assert_called_once()
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close.assert_called_once()
    finally:
        session.close()


def test_missing_measurement_does_not_prove_comparability():
    baseline = {
        "schema_version": workbench_latency.SCHEMA_VERSION,
        "per_turn_available": True,
        "summary": {"asr_final_ms": {"p50": 2}},
        "per_turn": [{"turn_id": "x", "group": "first_observed", "latencies_ms": {"asr_final_ms": 2}}],
        "recording_context": {
            "git_head": "a" * 40, "python": "3.12", "os": "Windows", "config_fingerprint": "b" * 64,
        },
    }
    comparison = workbench_latency.compare_baselines(baseline, baseline)
    assert comparison["comparable"] is False
    assert "measurement is unknown" in comparison["reasons"]


def test_failed_metadata_check_stays_unknown_on_export(tmp_path):
    config = workbench_latency._config_view(AppConfig())
    source = tmp_path / "metadata.json"
    source.write_text(json.dumps({"config": config, "config_fingerprint": "0" * 64}), encoding="utf8")
    context = workbench_latency.load_recording_metadata(source)
    assert context["config_fingerprint"] is None
    metrics = tmp_path / "metrics.json"
    metrics.write_text("{}", encoding="utf8")
    result, _ = workbench_latency.capture_baseline(
        metrics, measurement="simulated", label="audit", root=tmp_path,
        cfg=AppConfig(), git={}, recording_context=context,
    )
    assert result["recording_context"]["config_fingerprint"] is None
