"""Offline deterministic Provider regression through the real TTSWorker."""

import queue

import pytest

import tts.worker as worker_module
from runtime.control_dispatcher import ControlDispatcher
from tts.deterministic import DeterministicTTSProvider
from tts.worker import TTSWorker
from utils.payloads import PCMChunk, RuntimeEvent, Sentence


@pytest.fixture
def worker_output(monkeypatch):
    # Isolate imported queue aliases, preserving the process-wide singletons.
    pcm = queue.Queue()
    monkeypatch.setattr(worker_module, "PCMQueue", pcm)
    monkeypatch.setattr(worker_module, "SentenceQueue", queue.Queue())
    return pcm


class _EventRecorder:
    def __init__(self):
        self.events = []

    def on_control_event(self, event, payload=None):
        self.events.append((event, payload))


def _run_reply(provider, output):
    dispatcher = ControlDispatcher()
    recorder = _EventRecorder()
    dispatcher.register(recorder)
    worker = TTSWorker(provider=provider, dispatcher=dispatcher)
    # Use the real synchronous execution path, as test_tts_aggregate does.
    worker._stream_reply(Sentence("Test response.", "deterministic-test", 0, True))
    chunks = []
    while not output.empty():
        chunks.append(output.get_nowait())
    return worker, recorder.events, chunks


def test_deterministic_pcm_format_is_fixed():
    sentence = Sentence("Any text.", "format-test", 7, True)
    provider = DeterministicTTSProvider()
    first = list(provider.synthesize_stream(sentence))
    assert first == list(provider.synthesize_stream(sentence))
    assert len(first) == 1
    chunk = first[0]
    # PCMChunk's contract is 24kHz / 16bit mono: 10ms is 240 samples.
    assert chunk.data == b"\x00\x00" * 240
    assert chunk.conversation_id == sentence.conversation_id
    assert chunk.sentence_id == sentence.sentence_id
    assert chunk.chunk_index == 0
    assert chunk.is_last


def test_deterministic_provider_completes_real_worker(worker_output):
    worker, events, chunks = _run_reply(DeterministicTTSProvider(), worker_output)
    assert [event for event, _ in events] == [
        RuntimeEvent.TTS_STARTED, RuntimeEvent.TTS_DONE,
    ]
    assert b"".join(chunk.data for chunk in chunks) == b"\x00\x00" * 240
    assert sum(chunk.is_last for chunk in chunks) == 1
    assert chunks[-1].is_last and chunks[-1].data == b""
    assert worker._completed_streams == 1


def test_empty_audio_remains_worker_failure(worker_output):
    class EmptyProvider:
        def synthesize_stream(self, sentence):
            yield PCMChunk(b"", sentence.conversation_id, sentence.sentence_id, 0, True)

    worker, events, chunks = _run_reply(EmptyProvider(), worker_output)
    failures = [payload for event, payload in events if event == RuntimeEvent.TTS_FAILED]
    assert len(failures) == 1
    assert failures[0]["reason"] == "empty_audio"
    assert not any(event in (RuntimeEvent.TTS_STARTED, RuntimeEvent.TTS_DONE)
                   for event, _ in events)
    assert not any(chunk.data for chunk in chunks)
    assert worker._completed_streams == 0
