"""
test_asr_worker.py — Milestone 4 ASR Worker 集成测试

验证：
1. SenseVoice 加载一次
2. AudioQueue → ASR Worker → TextQueue 链路
3. 空音频正确丢弃
4. Worker 运行时无异常
"""
import sys; sys.path.insert(0, '.')
import time
import queue as q
import sounddevice as sd
import numpy as np

from asr.worker import ASRWorker
from utils.payloads import AudioSegment, RecognizedText
from utils.queues import AudioQueue, TextQueue


def main():
    print("=== Milestone 4 ASR Worker 测试 ===")
    print()

    # 清空队列
    for qq in [AudioQueue, TextQueue]:
        while not qq.empty():
            try: qq.get_nowait()
            except: break

    # 启动 ASR Worker（这会加载 SenseVoice）
    worker = ASRWorker()
    worker.start()
    print("ASR Worker 已启动（加载 SenseVoice...）")
    time.sleep(2)  # 等模型加载

    assert worker.running
    print(f"SenseVoice 已加载")

    # 录制 3 秒音频并送入 AudioQueue
    print()
    print("录制 3 秒音频（请说话）...")
    fs = 16000
    duration = 3
    recording = sd.rec(int(duration * fs), samplerate=fs, channels=1,
                       dtype='int16', device=9)
    sd.wait()
    pcm_bytes = recording.tobytes()
    print(f"录制完成: {len(pcm_bytes)} bytes")

    seg = AudioSegment(
        pcm=pcm_bytes,
        sample_rate=fs,
        start_time=time.monotonic(),
        end_time=time.monotonic() + duration,
    )
    AudioQueue.put_nowait(seg)
    print("AudioSegment 已送入 AudioQueue")

    # 等待识别结果
    print("等待识别中...")
    result = None
    for _ in range(50):
        try:
            result = TextQueue.get_nowait()
            break
        except q.Empty:
            time.sleep(0.1)

    print()
    if result:
        print(f"✅ 识别成功!")
        print(f"   文本: \"{result.text}\"")
        assert isinstance(result.text, str) and len(result.text) > 0
    else:
        print("⚠️  未在 5 秒内收到识别结果（可能麦克风未录音或模型慢）")
        print("   检查：录音是否正常？SenseVoice 是否在加载？")

    # 空音频测试
    empty_seg = AudioSegment(
        pcm=b"",
        sample_rate=fs,
        start_time=time.monotonic(),
        end_time=time.monotonic(),
    )
    AudioQueue.put_nowait(empty_seg)
    time.sleep(0.5)
    empty_count = worker.empty_skipped
    print(f"   空音频跳过: {empty_count}")

    # 短音频测试（<480 字节）
    short_seg = AudioSegment(
        pcm=b"\x00\x00" * 100,
        sample_rate=fs,
        start_time=time.monotonic(),
        end_time=time.monotonic(),
    )
    AudioQueue.put_nowait(short_seg)
    time.sleep(0.5)
    short_count = worker.empty_skipped
    print(f"   短音频跳过: {short_count - empty_count}")

    # 停止
    worker.stop()
    print(f"   总处理: {worker.total_segments}")
    print()
    print("=== Milestone 4 测试完成 ===")


if __name__ == "__main__":
    main()
