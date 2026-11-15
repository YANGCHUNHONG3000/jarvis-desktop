# audio/playback_buffer.py
"""
playback_buffer.py — PlaybackBuffer（AEC far-end reference，GPT 2026-08-05 提供的接线实现）

由真实播放时间线驱动的 AEC far-end reference。

写入流程：
    TTS PCMChunk
      -> append_tts(24k PCM16)
      -> 预生成16k reference

    Player实际从cache取出N字节
      -> on_render_bytes(N)
      -> 只授予对应数量reference的消费权限

读取流程：
    Capture每30ms
      -> pull_reference_frame()
      -> float32[480]

注意：
    on_render_bytes() 的整数必须是"本次真正从TTS cache消费的字节数"，
    不能是整个output callback的固定字节数，因为其中可能包含补零静音。
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
import math
import queue
import threading
from typing import Deque, Union

import numpy as np


BytesLike = Union[bytes, bytearray, memoryview]
RenderArg = Union[int, BytesLike, np.ndarray]


class _StreamingLinearResampler:
    """流式单声道 float32 重采样器。

    跨 chunk 保存输入尾样本和下一输出位置，不会因为 chunk 边界重复
    或遗漏样本。

    24k -> 16k 时，完整流中每3个输入样本产生2个输出样本。
    """

    def __init__(self, input_rate: int, output_rate: int) -> None:
        if input_rate <= 0 or output_rate <= 0:
            raise ValueError("sample rates must be positive")

        self._step = input_rate / output_rate
        self._src = np.empty(0, dtype=np.float32)
        self._next_pos = 0.0

    def reset(self) -> None:
        self._src = np.empty(0, dtype=np.float32)
        self._next_pos = 0.0

    def push(self, samples: np.ndarray) -> np.ndarray:
        incoming = np.asarray(samples, dtype=np.float32).reshape(-1)
        if incoming.size == 0:
            return np.empty(0, dtype=np.float32)

        if self._src.size:
            self._src = np.concatenate((self._src, incoming))
        else:
            self._src = incoming.copy()

        # 线性插值需要当前位置和下一个样本。
        if self._src.size < 2 or self._next_pos >= self._src.size - 1:
            return np.empty(0, dtype=np.float32)

        max_pos = self._src.size - 1
        count = int(
            math.floor(
                (max_pos - self._next_pos - 1e-12) / self._step
            )
        ) + 1

        if count <= 0:
            return np.empty(0, dtype=np.float32)

        positions = (
            self._next_pos
            + self._step * np.arange(count, dtype=np.float64)
        )
        # 浮点精度可能导致最后一个 position 恰好落在 max_pos 上，使
        # floor 后的 left == size-1，从而 left+1 越界（CFFI 回调里 IndexError）。
        # 硬钳制 left 到 [0, size-2]，保证 left+1 永远合法。
        max_left = self._src.size - 2
        left = np.minimum(
            np.floor(positions).astype(np.int64), max_left
        ).astype(np.int64)
        frac = (positions - left).astype(np.float32)

        # max_left<0（src.size<2）时 count 必为 0（前面已拦），此处不会发生。
        output = (
            self._src[left] * (1.0 - frac)
            + self._src[left + 1] * frac
        ).astype(np.float32, copy=False)

        self._next_pos += count * self._step

        # 保留下一次插值所需的锚点样本。
        drop = int(math.floor(self._next_pos))
        if drop:
            self._src = self._src[drop:]
            self._next_pos -= drop

        return output


@dataclass
class PlaybackBufferStats:
    tts_appended_samples_24k: int = 0
    rendered_samples_24k: int = 0

    generated_samples_16k: int = 0
    released_samples_16k: int = 0
    pulled_samples_16k: int = 0

    zero_filled_samples_16k: int = 0
    dropped_reference_samples_16k: int = 0

    reference_pull_frames: int = 0
    nonzero_reference_frames: int = 0
    queued_reference_samples_16k: int = 0

    last_reference_rms: float = 0.0
    conservation_error_samples: float = 0.0


class PlaybackBuffer:
    """由真实播放时间线驱动的AEC far-end reference。"""

    INPUT_RATE = 24_000
    OUTPUT_RATE = 16_000
    FRAME_SAMPLES = 480

    def __init__(
        self,
        *,
        frame_samples: int = FRAME_SAMPLES,
        max_reference_seconds: float = 30.0,
    ) -> None:
        self._frame_samples = int(frame_samples)
        # Kept for API/backwards compatibility and diagnostics.  This is not a
        # truncation limit: Player may ingest a long reply ahead of the DAC,
        # and removing either end of that future timeline makes AEC consume a
        # reference that no longer matches the audio currently being rendered.
        self._max_reference_samples = int(
            max_reference_seconds * self.OUTPUT_RATE
        )

        if self._frame_samples <= 0:
            raise ValueError("frame_samples must be positive")
        if self._max_reference_samples <= 0:
            raise ValueError("max_reference_seconds must be positive")

        self._lock = threading.Lock()

        # 已经由append_tts生成，但尚未到实际播放时刻的reference。
        self._future_chunks: Deque[np.ndarray] = deque()
        self._future_head_offset = 0
        self._future_samples = 0

        # 已从reference时间线消费的16k样本总数。
        self._consumed_reference_samples = 0

        # output callback只向这里put整数，不做锁等待、重采样或数组拼接。
        self._render_events: queue.SimpleQueue[int] = queue.SimpleQueue()

        self._resampler = _StreamingLinearResampler(
            input_rate=self.INPUT_RATE,
            output_rate=self.OUTPUT_RATE,
        )

        self._stats = PlaybackBufferStats()

    @staticmethod
    def _to_pcm16_bytes(
        value: Union[BytesLike, np.ndarray],
    ) -> bytes:
        if isinstance(value, (bytes, bytearray, memoryview)):
            data = bytes(value)
            if len(data) % 2:
                raise ValueError("PCM16 byte length must be even")
            return data

        array = np.asarray(value).reshape(-1)

        if np.issubdtype(array.dtype, np.floating):
            array = np.rint(
                np.clip(array, -1.0, 1.0) * 32767.0
            )

        return array.astype("<i2", copy=False).tobytes()

    def append_tts(
        self,
        chunk_24k_int16: Union[BytesLike, np.ndarray],
    ) -> None:
        """加入尚未播放的24k PCM16 TTS音频。

        这个方法应在Player线程取得PCMChunk时调用，不要在输出callback里调用。
        """
        data = self._to_pcm16_bytes(chunk_24k_int16)
        if not data:
            return

        source_i16 = np.frombuffer(data, dtype="<i2")
        source_f32 = source_i16.astype(np.float32) / 32768.0

        with self._lock:
            reference = self._resampler.push(source_f32)

            if reference.size:
                self._future_chunks.append(reference)
                self._future_samples += int(reference.size)

            self._stats.tts_appended_samples_24k += int(
                source_i16.size
            )
            self._stats.generated_samples_16k += int(
                reference.size
            )

            self._refresh_locked()

    def on_render_bytes(self, rendered: RenderArg) -> None:
        """推进真实播放时间线，设计为output callback安全。

        推荐传入：
            本次真正从TTS cache中取出的PCM16字节数。

        也接受bytes/ndarray，仅使用其长度，不在callback中重采样。
        """
        if isinstance(rendered, int):
            byte_count = rendered
        elif isinstance(rendered, np.ndarray):
            byte_count = int(rendered.size * rendered.dtype.itemsize)
        else:
            byte_count = len(rendered)

        if byte_count < 0 or byte_count % 2:
            raise ValueError(
                "rendered PCM16 byte count must be non-negative/even"
            )

        if byte_count:
            # SimpleQueue无界；这里不等待其他线程持有PlaybackBuffer锁。
            self._render_events.put(byte_count // 2)

    def pull_reference_frame(self) -> np.ndarray:
        """返回固定float32[480] reference，永不阻塞。

        尚未播放或数据不足部分填零。
        """
        output = np.zeros(
            self._frame_samples,
            dtype=np.float32,
        )

        with self._lock:
            self._drain_render_events_locked()

            # 只有真正已播放的24k样本，才能释放对应16k reference。
            allowed_total = min(
                self._stats.generated_samples_16k,
                (
                    self._stats.rendered_samples_24k
                    * self.OUTPUT_RATE
                ) // self.INPUT_RATE,
            )

            available_credit = max(
                0,
                allowed_total - self._consumed_reference_samples,
            )

            target = min(
                self._frame_samples,
                available_credit,
            )

            written = 0

            while written < target and self._future_chunks:
                head = self._future_chunks[0]
                available = (
                    int(head.size) - self._future_head_offset
                )
                take = min(target - written, available)

                start = self._future_head_offset
                output[written:written + take] = (
                    head[start:start + take]
                )

                written += take
                self._future_head_offset += take
                self._future_samples -= take

                if self._future_head_offset >= head.size:
                    self._future_chunks.popleft()
                    self._future_head_offset = 0

            self._consumed_reference_samples += written

            self._stats.released_samples_16k = (
                self._consumed_reference_samples
            )
            self._stats.reference_pull_frames += 1
            self._stats.pulled_samples_16k += (
                self._frame_samples
            )
            self._stats.zero_filled_samples_16k += (
                self._frame_samples - written
            )

            rms = float(
                np.sqrt(np.mean(output * output))
            )
            self._stats.last_reference_rms = rms

            if rms > 1e-6:
                self._stats.nonzero_reference_frames += 1

            self._refresh_locked()

        return output

    def clear(self) -> None:
        """Player flush/interrupt时清除旧播放参考，避免陈旧reference污染下一轮。"""
        with self._lock:
            self._future_chunks.clear()
            self._future_head_offset = 0
            self._future_samples = 0
            self._consumed_reference_samples = 0

            self._resampler.reset()
            self._stats = PlaybackBufferStats()

            while True:
                try:
                    self._render_events.get_nowait()
                except queue.Empty:
                    break

    reset = clear

    def stats(self) -> dict:
        with self._lock:
            self._drain_render_events_locked()
            self._refresh_locked()
            return asdict(self._stats)

    def _drain_render_events_locked(self) -> None:
        rendered_delta = 0

        while True:
            try:
                rendered_delta += self._render_events.get_nowait()
            except queue.Empty:
                break

        if rendered_delta:
            # 不允许真实播放进度超过已append的TTS样本。
            self._stats.rendered_samples_24k = min(
                self._stats.tts_appended_samples_24k,
                self._stats.rendered_samples_24k
                + rendered_delta,
            )

    def _refresh_locked(self) -> None:
        self._stats.queued_reference_samples_16k = (
            self._future_samples
        )

        expected = (
            self._stats.tts_appended_samples_24k
            * self.OUTPUT_RATE
            / self.INPUT_RATE
        )

        self._stats.conservation_error_samples = (
            self._stats.generated_samples_16k
            - expected
        )
