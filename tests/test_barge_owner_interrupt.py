import queue
from pathlib import Path

import numpy as np

import asr.speaker_verify as speaker_verify_module
from asr.speaker_verify import SpeakerVerifyWorker
from utils.payloads import AudioSegment, CancellationToken


class _State:
    value = "speaking"


class _Controller:
    def __init__(self):
        self.state = _State()
        self.interrupts = 0

    def on_vad_trigger(self):
        self.interrupts += 1
        self.state.value = "listening"


def test_owner_verified_candidate_interrupts_before_asr(monkeypatch):
    raw = queue.Queue()
    verified = queue.Queue()
    monkeypatch.setattr(speaker_verify_module, "_consumer_queue", lambda: raw)
    monkeypatch.setattr(speaker_verify_module, "VerifiedAudioQueue", verified)

    controller = _Controller()
    cancel = CancellationToken()
    worker = object.__new__(SpeakerVerifyWorker)
    worker._cancel = cancel
    worker._controller = controller
    worker._total_segments = 0
    worker._verified_segments = 0
    worker._rejected_segments = 0
    worker.verify = lambda segment: True

    segment = AudioSegment(
        pcm=np.full(8000, 1000, dtype=np.int16).tobytes(),
        sample_rate=16000,
        start_time=1.0,
        end_time=1.5,
        barge_candidate=True,
    )
    raw.put(segment)
    raw.put(AudioSegment(pcm=b"", sample_rate=16000, start_time=2.0, end_time=2.0))

    # Process the candidate, then make the next queue read terminate the loop.
    original_get = raw.get
    calls = 0

    def get_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            cancel.cancel()
            raise queue.Empty
        return original_get(*args, **kwargs)

    monkeypatch.setattr(raw, "get", get_once)
    worker._work_loop()

    assert controller.interrupts == 1
    assert verified.get_nowait() is segment


def test_non_candidate_never_interrupts_owner_path(monkeypatch):
    controller = _Controller()
    worker = object.__new__(SpeakerVerifyWorker)
    worker._controller = controller
    worker._total_segments = 1

    segment = AudioSegment(
        pcm=b"\0\0" * 8000,
        sample_rate=16000,
        start_time=1.0,
        end_time=1.5,
        barge_candidate=False,
    )

    assert worker._interrupt_if_verified_barge(segment) is False
    assert controller.interrupts == 0


def test_production_runtime_injects_controller_into_speaker_verify_worker():
    """Keep the owner-SV interrupt path connected in the production entrypoint."""
    source = (Path(__file__).parents[1] / "run_with_speaker.py").read_text(
        encoding="utf-8"
    )
    worker_call = source.split("sv_worker = SpeakerVerifyWorker(", 1)[1].split(
        ")", 1
    )[0]

    assert "controller=controller" in worker_call
