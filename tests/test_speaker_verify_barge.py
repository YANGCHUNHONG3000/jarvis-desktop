import numpy as np

from asr.speaker_verify import SpeakerVerifyWorker
from utils.payloads import AudioSegment


class _Controller:
    class _State:
        value = "speaking"
    state = _State()


def _worker(similarity: float):
    worker = object.__new__(SpeakerVerifyWorker)
    worker._controller = _Controller()
    worker._threshold = 0.30
    worker._barge_threshold = 0.34
    worker._voiceprint_embedding = np.asarray([1.0, 0.0])
    worker._cache_lock = __import__("threading").Lock()
    worker._conv_cache = {}
    worker._extract_embedding = lambda pcm: np.asarray(
        [similarity, (1.0 - similarity ** 2) ** 0.5]
    )
    return worker


def _segment(candidate: bool):
    return AudioSegment(
        pcm=b"\0\0" * 8000, sample_rate=16000,
        start_time=1.0, end_time=2.0, barge_candidate=candidate,
    )


def test_playback_candidate_uses_stricter_owner_threshold():
    assert _worker(0.33).verify(_segment(candidate=True)) is False
    assert _worker(0.35).verify(_segment(candidate=True)) is True


def test_non_candidate_is_rejected_while_speaking():
    assert _worker(0.99).verify(_segment(candidate=False)) is False
