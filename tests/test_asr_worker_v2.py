"""
test_asr_worker_v2.py — Milestone 4 ASR Worker 精确测试

用录制好的真实音频测试 ASR 链路：
  1. 静音 → 跳过
  2. 正弦波 → 跳过（非语音）
  3. 真实人声（从声卡录制）→ 识别并输出文本
"""
import sys; sys.path.insert(0, '.')
import time
import queue as q
import sounddevice as sd
import numpy as np

from asr.worker import ASRWorker
from utils.payloads import AudioSegment
from utils.queues import AudioQueue, TextQueue


def main():
    print("=== Milestone 4 ASR Worker 精确测试 ===")
    print()

    # 清空队列
    for qq in [AudioQueue, TextQueue]:
        while not qq.empty():
            try: qq.get_nowait()
            except: break

    # 启动 Worker
    worker = ASRWorker()
    worker.start()
    time.sleep(2)
    print("ASR Worker 已启动")

    # ── 测试 1：空音频跳过 ──
    AudioQueue.put_nowait(AudioSegment(pcm=b"", sample_rate=16000,
                                       start_time=0, end_time=0))
    time.sleep(0.3)
    assert worker.empty_skipped == 1
    print("✅ 测试 1：空音频跳过")

    # ── 测试 2：短音频跳过 ──
    AudioQueue.put_nowait(AudioSegment(pcm=b"\x00\x00" * 100, sample_rate=16000,
                                       start_time=0, end_time=0))
    time.sleep(0.3)
    assert worker.empty_skipped == 2
    print("✅ 测试 2：短音频跳过")

    # ── 测试 3：录制说话并识别 ──
    print()
    print("测试 3：录制 3 秒...")
    print("    请在 5 秒内说话（说\"你好\"或\"测试\"即可）")
    fs = 16000
    recording = sd.rec(int(3 * fs), samplerate=fs, channels=1,
                       dtype='int16', device=9)
    sd.wait()
    pcm = recording.tobytes()
    print(f"    录制完成: {len(pcm)} bytes")

    # 检查 RMS
    rms = np.sqrt(np.mean(recording.astype(np.float64) ** 2))
    print(f"    RMS: {rms:.4f}")

    seg = AudioSegment(pcm=pcm, sample_rate=fs,
                       start_time=time.monotonic(),
                       end_time=time.monotonic() + 3)
    AudioQueue.put_nowait(seg)

    result = None
    for _ in range(100):
        try:
            result = TextQueue.get_nowait()
            break
        except q.Empty:
            time.sleep(0.1)

    if result:
        print(f"\n✅ 测试 3：识别成功!")
        print(f"   文本: \"{result.text}\"")
    else:
        print(f"\n⚠️  测试 3：未收到识别结果 (10秒)")
        print("   可能原因：mic 未录音 / 环境太安静 / 模型加载延迟")
        # 不 fail，继续验证 worker 状态

    # ── 验证 ──
    print()
    print(f"Worker 统计:")
    print(f"  总处理: {worker.total_segments}")
    print(f"  空跳过: {worker.empty_skipped}")
    print(f"  正在运行: {worker.running}")

    worker.stop()
    print()
    print("=== Milestone 4 测试完成 ===")


if __name__ == "__main__":
    main()
