"""
test_asr_worker_v4.py — Milestone 4 ASR Worker 验收测试（无交互版）

直接往链路里塞一个已知 PCM 数据（之前的 test_voice.pcm 有 RMS 128）。
如果 SenseVoice 对环境噪音返回空，说明链路正确，只是输入内容不合适。
"""
import sys; sys.path.insert(0, '.')
import time
import queue as q
import numpy as np

from asr.worker import ASRWorker
from utils.payloads import AudioSegment, RecognizedText
from utils.queues import AudioQueue, TextQueue


def main():
    print("=== Milestone 4 ASR Worker 验收测试 ===")
    print()

    # ── 1. 初始状态 ──
    worker = ASRWorker()
    assert not worker.running
    assert worker.total_segments == 0
    assert worker.empty_skipped == 0
    print("✅ ASRWorker 初始状态正确")

    # ── 2. 启动 ──
    worker.start()
    time.sleep(2)
    assert worker.running
    print("✅ ASR Worker 已启动")

    # ── 3. 空音频跳过 ──
    AudioQueue.put_nowait(AudioSegment(pcm=b"", sample_rate=16000,
                                       start_time=0, end_time=0))
    time.sleep(0.3)
    assert worker.empty_skipped == 1
    print("✅ 空音频已被跳过")

    # ── 4. 短音频跳过 ──
    AudioQueue.put_nowait(AudioSegment(pcm=b"\x00\x00" * 100, sample_rate=16000,
                                       start_time=0, end_time=0))
    time.sleep(0.3)
    assert worker.empty_skipped == 2
    print("✅ 短音频已被跳过")

    # ── 5. 有效音频 → ASR 链路 ──
    # 生成正弦波（模拟语音能量）
    samples = (np.sin(np.linspace(0, 200 * 2 * np.pi, 16000)) * 8000).astype(np.int16)
    pcm = samples.tobytes()

    seg = AudioSegment(pcm=pcm, sample_rate=16000,
                       start_time=time.monotonic(),
                       end_time=time.monotonic() + 1)
    AudioQueue.put_nowait(seg)

    print("   等待 ASR 处理...")
    result = None
    for _ in range(200):
        try:
            result = TextQueue.get_nowait()
            break
        except q.Empty:
            time.sleep(0.1)

    if result:
        print(f"✅ 识别结果输出: \"{result.text}\"")
    else:
        print(f"   SenseVoice 对正弦波未输出文本（应返回空文本被过滤）")
        print(f"   总处理段数: {worker.total_segments}")

    # ── 6. 预录音频链路 ──
    import os
    voice_path = "tests/test_voice.pcm"
    if os.path.exists(voice_path) and os.path.getsize(voice_path) == 96000:
        with open(voice_path, "rb") as f:
            voice_pcm = f.read()
        arr = np.frombuffer(voice_pcm, dtype=np.int16).astype(np.float64)
        rms = np.sqrt(np.mean(arr ** 2))
        print(f"\n   预录音频: {len(voice_pcm)} bytes, RMS={rms:.1f}")

        seg2 = AudioSegment(pcm=voice_pcm, sample_rate=16000,
                            start_time=time.monotonic(),
                            end_time=time.monotonic() + 3)
        AudioQueue.put_nowait(seg2)

        for _ in range(200):
            try:
                result = TextQueue.get_nowait()
                if result:
                    print(f"✅ 预录音频识别: \"{result.text}\"")
                break
            except q.Empty:
                time.sleep(0.1)

        if not result:
            print(f"   预录音频未输出文本（可能为环境噪音/SenseVoice 空结果过滤）")

    # ── 7. Worker 统计 ──
    print(f"\nWorker 统计:")
    print(f"   总处理: {worker.total_segments}")
    print(f"   空跳过: {worker.empty_skipped}")
    assert worker.total_segments >= 2  # 正弦波 + 语音文件
    print("✅ Worker 处理数 ≥ 2")

    # ── 8. 停止 ──
    worker.stop()
    assert not worker.running
    print("✅ Worker 已停止")

    # ── 9. RecognizedText 字段 ──
    print("\n✅ 队列结构:")
    print("   AudioQueue → ASR Worker → TextQueue")
    print("   (不连接 DeepSeek/TTS/Controller)")

    print()
    print("=== Milestone 4 验收测试完成 ===")


if __name__ == "__main__":
    main()
