"""Hardware-free checks for the validation FIFO/EOS consumer."""

import queue
import time

import pytest

from runtime.control_dispatcher import ControlDispatcher
from utils.payloads import PCMChunk, RuntimeEvent
from validation.headless_pcm import HeadlessPCMConsumer


class Recorder:
    def __init__(self):
        self.events = []

    def on_control_event(self, event, payload=None):
        if event == RuntimeEvent.PLAYBACK_DONE:
            self.events.append(payload)


def wait_until(condition):
    deadline = time.monotonic() + 2.0
    while not condition():
        assert time.monotonic() < deadline, "headless consumer timed out"
        time.sleep(0.005)


def pcm(data=b"\0\0", *, conv="test", sent=0, last=False):
    return PCMChunk(data, conv, sent, 0, last)


@pytest.fixture
def sink():
    output = queue.Queue(maxsize=2)
    dispatcher = ControlDispatcher()
    recorder = Recorder()
    consumer = HeadlessPCMConsumer(dispatcher, output)
    dispatcher.register(consumer)
    dispatcher.register(recorder)
    consumer.start()
    try:
        yield consumer, output, dispatcher, recorder
    finally:
        consumer.stop()
        assert not consumer.snapshot()["thread_alive"]
        assert not consumer.snapshot()["error"]


def test_empty_eos_does_not_complete(sink):
    consumer, output, _, recorder = sink
    output.put(pcm(b"", last=True))
    wait_until(lambda: consumer.snapshot()["rejected_terminals"] == 1)
    assert recorder.events == []
    assert consumer.is_idle


def test_nonempty_pcm_requires_matching_eos(sink):
    consumer, output, _, recorder = sink
    output.put(pcm())
    wait_until(lambda: consumer.snapshot()["batch_open"])
    assert not consumer.is_idle
    assert recorder.events == []
    output.put(pcm(b"", conv="wrong", last=True))
    output.put(pcm(b"", sent=1, last=True))
    wait_until(lambda: consumer.snapshot()["rejected_terminals"] == 2)
    assert recorder.events == []
    assert not consumer.is_idle
    output.put(pcm(b"", last=True))
    wait_until(lambda: len(recorder.events) == 1)
    assert consumer.is_idle


@pytest.mark.parametrize("event", [RuntimeEvent.FLUSH_PCM, RuntimeEvent.INTERRUPT,
                                   RuntimeEvent.TTS_FAILED])
def test_flush_then_late_eos_never_completes(sink, event):
    consumer, output, dispatcher, recorder = sink
    output.put(pcm())
    wait_until(lambda: consumer.snapshot()["batch_open"])
    dispatcher.broadcast(event)
    output.put(pcm(b"", last=True))
    wait_until(lambda: consumer.snapshot()["rejected_terminals"] == 1)
    assert consumer.is_idle
    assert recorder.events == []


def test_continuous_batches_reuse_key_and_drain_bounded_queue(sink):
    consumer, output, _, recorder = sink
    for _ in range(2):
        for _ in range(20):
            output.put(pcm(), timeout=1.0)
        output.put(pcm(b"", last=True), timeout=1.0)
    wait_until(lambda: len(recorder.events) == 2)
    output.put(pcm(b"", last=True))  # duplicate terminal
    wait_until(lambda: consumer.snapshot()["rejected_terminals"] == 1)
    assert consumer.is_idle
    assert consumer.snapshot()["consumed_pcm_bytes"] == 80
    assert consumer.snapshot()["completed_batches"] == 2
    assert all(event["headless"] and event["sink"] == "discard"
               and event["consumed_pcm_bytes"] == 40 for event in recorder.events)


def test_nested_flush_callback_and_shutdown_cleanup(sink):
    consumer, output, dispatcher, recorder = sink

    class NestedFlush:
        def on_control_event(self, event, payload=None):
            if event == RuntimeEvent.PLAYBACK_DONE:
                dispatcher.broadcast(RuntimeEvent.FLUSH_PCM)

    dispatcher.register(NestedFlush())
    output.put(pcm())
    output.put(pcm(b"", last=True))
    wait_until(lambda: len(recorder.events) == 1)
    dispatcher.broadcast(RuntimeEvent.SHUTDOWN)
    assert not consumer.snapshot()["thread_alive"]
    assert consumer.snapshot()["stop_requested"]
