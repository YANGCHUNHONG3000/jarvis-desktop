import numpy as np

from audio.playback_buffer import PlaybackBuffer


def test_prefetched_long_reply_keeps_reference_at_current_render_head():
    """A long prefetched reply must not discard the reference playing now."""
    buffer = PlaybackBuffer(frame_samples=480, max_reference_seconds=0.5)

    # Two seconds exceed the historical 0.5 s cap.  The first second is
    # positive and the second negative so losing the head is observable.
    first = np.full(24_000, 12_000, dtype=np.int16)
    second = np.full(24_000, -12_000, dtype=np.int16)
    buffer.append_tts(first)
    buffer.append_tts(second)

    # 720 samples at 24 kHz authorize exactly one 480-sample 16 kHz frame.
    buffer.on_render_bytes(720 * 2)
    reference = buffer.pull_reference_frame()

    assert reference.shape == (480,)
    assert float(reference.mean()) > 0.3
    stats = buffer.stats()
    assert stats["nonzero_reference_frames"] == 1
    assert stats["dropped_reference_samples_16k"] == 0


def test_clear_discards_prefetched_long_reply_atomically():
    buffer = PlaybackBuffer(frame_samples=480, max_reference_seconds=0.5)
    buffer.append_tts(np.full(48_000, 10_000, dtype=np.int16))

    buffer.clear()
    buffer.on_render_bytes(720 * 2)

    assert np.count_nonzero(buffer.pull_reference_frame()) == 0
    stats = buffer.stats()
    assert stats["queued_reference_samples_16k"] == 0
    assert stats["generated_samples_16k"] == 0
