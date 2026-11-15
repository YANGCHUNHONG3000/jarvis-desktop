import numpy as np

from audio.speech_gate import SileroSpeechGate


class _Model:
    def __init__(self, probabilities):
        self.probabilities = iter(probabilities)
        self.reset_count = 0

    def __call__(self, window, sample_rate):
        assert tuple(window.shape) == (512,)
        assert sample_rate == 16000
        return np.asarray(next(self.probabilities), dtype=np.float32)

    def reset_states(self):
        self.reset_count += 1


def _gate(probabilities):
    gate = object.__new__(SileroSpeechGate)
    gate.threshold = 0.55
    gate._buffer = np.empty(0, dtype=np.float32)
    gate._probability = 0.0
    gate._available = True
    gate._error = ""
    gate._model = _Model(probabilities)
    return gate


def test_adapts_480_sample_capture_frames_to_512_sample_model_windows():
    gate = _gate([0.2, 0.8])
    assert gate.process(np.zeros(480, dtype=np.int16)) == (False, 0.0)
    assert gate.process(np.zeros(480, dtype=np.int16))[0] is False
    assert gate.process(np.zeros(480, dtype=np.int16))[0] is True


def test_reset_clears_streaming_state():
    gate = _gate([0.9])
    gate.process(np.zeros(480, dtype=np.int16))
    gate.reset()
    assert gate.probability == 0.0
    assert gate._buffer.size == 0
    assert gate._model.reset_count == 1
