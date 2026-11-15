import numpy as np

import audio.capture as capture_module
from audio.capture import Capture
from asr.speaker_verify import SpeakerVerifyWorker
from utils.payloads import AudioSegment, Frame


def _worker():
    worker = object.__new__(SpeakerVerifyWorker)
    worker._controller = None
    worker._threshold = 0.30
    worker._barge_threshold = 0.34
    worker._voiceprint_embedding = np.asarray([1.0, 0.0])
    worker._cache_lock = __import__("threading").Lock()
    worker._conv_cache = {}
    worker.seen_pcm = None

    def extract(pcm):
        worker.seen_pcm = pcm
        return np.asarray([1.0, 0.0])

    worker._extract_embedding = extract
    return worker


def test_barge_sv_uses_raw_mic_while_asr_keeps_aec_pcm():
    processed = b"processed-aec"
    raw = b"raw-microphone"
    segment = AudioSegment(
        pcm=processed,
        verification_pcm=raw,
        sample_rate=16000,
        start_time=1.0,
        end_time=2.0,
        barge_candidate=True,
    )
    worker = _worker()

    assert worker.verify(segment) is True
    assert worker.seen_pcm == raw
    assert segment.pcm == processed


def test_normal_sv_does_not_switch_to_auxiliary_audio():
    processed = b"ordinary-processed"
    segment = AudioSegment(
        pcm=processed,
        verification_pcm=b"must-not-be-used",
        sample_rate=16000,
        start_time=1.0,
        end_time=2.0,
        barge_candidate=False,
    )
    worker = _worker()

    assert worker.verify(segment) is True
    assert worker.seen_pcm == processed


def test_capture_preserves_aligned_raw_mic_for_barge_sv(monkeypatch):
    output = __import__("queue").Queue()
    monkeypatch.setattr(capture_module, "_output_queue", lambda: output)

    capture = object.__new__(Capture)
    capture._speech_frames = [
        Frame(pcm=b"\x01\x00" * 480, raw_pcm=b"\x11\x00" * 480,
              timestamp=1.0, energy=300.0, sequence=1),
        Frame(pcm=b"\x02\x00" * 480, raw_pcm=b"\x22\x00" * 480,
              timestamp=1.03, energy=250.0, sequence=2),
    ]
    capture._interrupt_triggered = True
    capture._interrupt_energy_counter = 6
    capture._last_commit_hash = ""
    capture._last_commit_mono = 0.0
    capture._vad_inference_total_ms = 0.0
    capture._metrics = None
    capture._current_conversation_id = "conv"
    capture._voice_baseline = False

    capture._flush_audio_segment()
    segment = output.get_nowait()

    assert segment.barge_candidate is True
    assert segment.pcm == (b"\x01\x00" * 480 + b"\x02\x00" * 480)
    assert segment.verification_pcm == (
        b"\x11\x00" * 480 + b"\x22\x00" * 480
    )
