from collections import deque

from utils.payloads import AudioSegment, RecognizedText
from run_with_speaker import _promote_verified_barge, _take_text_while_speaking


def test_barge_candidate_survives_audio_to_text_contract():
    segment = AudioSegment(
        pcm=b"\0\0" * 512, sample_rate=16000,
        start_time=1.0, end_time=2.0, barge_candidate=True,
    )
    text = RecognizedText(
        text="继续", timestamp=segment.end_time,
        conversation_id=segment.conversation_id,
        barge_candidate=segment.barge_candidate,
    )
    assert text.barge_candidate is True


def test_only_verified_barge_payload_promotes_physical_interrupt():
    class Controller:
        calls = 0
        def on_vad_trigger(self):
            self.calls += 1
    controller = Controller()
    ordinary = RecognizedText(text="继续", timestamp=1.0)
    verified = RecognizedText(text="继续", timestamp=2.0, barge_candidate=True)
    assert _promote_verified_barge(controller, ordinary) is False
    assert _promote_verified_barge(controller, verified) is True
    assert controller.calls == 1


def test_asr_refill_cannot_crash_verified_barge_promotion():
    """Regression: producer refills TextQueue immediately after main dequeues.

    The old dequeue→put_nowait round trip raised queue.Full here and killed
    run_with_speaker.py.  The verified command must instead remain locally
    owned, while the producer's newer item stays queued.
    """
    verified = RecognizedText(
        text="喂", timestamp=2.0, barge_candidate=True)
    newer = RecognizedText(text="微信通话背景声", timestamp=2.1)

    class Controller:
        calls = 0
        def on_vad_trigger(self):
            self.calls += 1

    class RefilledQueue:
        items = [verified]
        @classmethod
        def get_nowait(cls):
            item = cls.items.pop(0)
            # Simulate the ASR producer winning the race and refilling the
            # bounded queue before the main thread continues.
            cls.items.append(newer)
            return item

    controller = Controller()
    pending = _take_text_while_speaking(controller, RefilledQueue)

    assert pending is verified
    assert controller.calls == 1
    assert RefilledQueue.items == [newer]


def test_ordinary_speaking_text_is_held_without_requeue():
    ordinary = RecognizedText(text="稍后处理", timestamp=3.0)

    class Controller:
        calls = 0
        def on_vad_trigger(self):
            self.calls += 1

    class Queue:
        items = [ordinary]
        @classmethod
        def get_nowait(cls):
            return cls.items.pop(0)

    controller = Controller()
    pending = _take_text_while_speaking(controller, Queue)

    assert pending is ordinary
    assert controller.calls == 0
    assert Queue.items == []


def test_ordinary_text_cannot_head_of_line_block_later_verified_barge():
    """A call transcript buffered first must not hide a later stop command."""
    ordinary = RecognizedText(text="微信通话背景声", timestamp=4.0)
    verified = RecognizedText(
        text="等一下", timestamp=4.1, barge_candidate=True)

    class Controller:
        calls = 0
        def on_vad_trigger(self):
            self.calls += 1

    class Queue:
        items = [ordinary, verified]
        @classmethod
        def get_nowait(cls):
            return cls.items.pop(0)

    controller = Controller()
    pending = deque()

    first = _take_text_while_speaking(controller, Queue)
    pending.append(first)
    second = _take_text_while_speaking(controller, Queue)
    if second.barge_candidate:
        pending.appendleft(second)

    assert controller.calls == 1
    assert list(pending) == [verified, ordinary]
    assert Queue.items == []
