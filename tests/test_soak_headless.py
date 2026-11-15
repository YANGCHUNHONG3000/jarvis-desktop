"""Failure cleanup for the headless validation composition; no cloud/hardware."""

import pytest

import tts.worker
import validation.headless_pcm
from validation import soak_runner


@pytest.mark.parametrize("failure", ["construct", "start"])
def test_headless_consumer_stops_when_tts_setup_fails(monkeypatch, failure):
    consumers = []
    stopped = []
    real_consumer = validation.headless_pcm.HeadlessPCMConsumer

    class RecordingConsumer(real_consumer):
        def __init__(self, *args):
            super().__init__(*args)
            consumers.append(self)

    class Metrics:
        def start(self):
            pass

        def stop(self):
            stopped.append("metrics")

    class BrokenWorker:
        def __init__(self, **kwargs):
            if failure == "construct":
                raise RuntimeError("injected setup failure")

        def start(self):
            raise RuntimeError("injected setup failure")

        def stop(self):
            stopped.append("tts")

    monkeypatch.setattr(validation.headless_pcm, "HeadlessPCMConsumer", RecordingConsumer)
    monkeypatch.setattr(soak_runner, "MetricsCollector", Metrics)
    monkeypatch.setattr(tts.worker, "TTSWorker", BrokenWorker)
    with pytest.raises(RuntimeError, match="injected setup failure"):
        soak_runner.run_soak(no_player=True, llm_provider=object(), tts_provider=object())
    assert len(consumers) == 1
    assert consumers[0].snapshot()["stop_requested"]
    assert not consumers[0].snapshot()["thread_alive"]
    assert not consumers[0].snapshot()["error"]
    assert "metrics" in stopped
    assert ("tts" in stopped) == (failure == "start")
