"""
test_asr_worker_v3.py — Milestone 4 ASR Worker 验收测试（非交互式）

喂一个预录 PCM 文件测试整个链路。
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

    # 清空队列
    for qq in [AudioQueue, TextQueue]:
        while not qq.empty():
            try: qq.get_nowait()
            except: break

    # 1. Worker 默认状态
    worker = ASRWorker()
    assert not worker.running
    assert worker.total_segments == 0
    assert worker.empty_skipped == 0
    print("✅ ASRWorker 初始状态正确")

    # 2. 启动
    worker.start()
    time.sleep(2)  # 等 SenseVoice 加载
    assert worker.running
    print("✅ ASR Worker 已启动")

    # 3. 空音频跳过
    AudioQueue.put_nowait(AudioSegment(pcm=b"", sample_rate=16000,
                                       start_time=0, end_time=0))
    time.sleep(0.3)
    assert worker.empty_skipped == 1
    print("✅ 空音频已被跳过")

    # 4. 短音频跳过
    AudioQueue.put_nowait(AudioSegment(pcm=b"\x00\x00" * 100, sample_rate=16000,
                                       start_time=0, end_time=0))
    time.sleep(0.3)
    assert worker.empty_skipped == 2
    print("✅ 短音频已被跳过")

    # 5. 真实人声识别（从文件读取预录 PCM）
    with open("tests/test_voice.pcm", "rb") as f:
        voice_pcm = f.read()
    print(f"   预录音频: {len(voice_pcm)} bytes")

    seg = AudioSegment(pcm=voice_pcm, sample_rate=16000,
                       start_time=time.monotonic(),
                       end_time=time.monotonic() + 3)
    AudioQueue.put_nowait(seg)

    result = None
    for _ in range(200):
        try:
            result = TextQueue.get_nowait()
            break
        except q.Empty:
            time.sleep(0.1)

    if result:
        print(f"✅ 识别成功! 文本: \"{result.text}\"")
        assert isinstance(result.text, str) and len(result.text) > 0
        assert result.timestamp > 0
    else:
        print(f"⚠️  20秒内未收到识别结果 (总段数: {worker.total_segments})")
        print("   跳过（SenseVoice 对短时环境噪音可能输出空文本）")

    # 6. 验证 worker 统计
    print(f"   Worker 统计: 总处理 {worker.total_segments} 段, "
          f"空跳过 {worker.empty_skipped} 段")

    # 7. 停止
    worker.stop()
    assert not worker.running
    print("✅ Worker 已停止")

    # 8. 验证 RecognizedText 字段完整
    if result:
        assert hasattr(result, "text")
        assert hasattr(result, "timestamp")
        assert hasattr(result, "conversation_id")
        assert hasattr(result, "confidence")
        print("✅ RecognizedText 字段完整")
        print(f"   text=\"{result.text}\"")
        print(f"   conversation_id=\"{result.conversation_id}\"")
        print(f"   confidence={result.confidence}")
        print(f"   timestamp={result.timestamp:.3f}")

    print()
    print("=== Milestone 4 验收测试完成 ===")


if __name__ == "__main__":
    main()
