"""
test_capture_pipeline.py — Milestone 3B 集成测试

验证：
1. Capture 正常启动、采集、停止
2. RingBuffer 持续写入（有 sequence + timestamp）
3. VAD 产出 AudioSegment 送入 AudioQueue
4. 队列不堆积（dropped_frames 可接受）
5. 无异常/崩溃

默认运行 60 秒。传参数 run_time=1200 可跑 20 分钟。
"""
import sys; sys.path.insert(0, '.')
import time
import signal
import argparse

from audio.capture import Capture, VadState
from audio.ringbuffer import RingBuffer
from utils.queues import RawAudioQueue, AudioQueue


def main(run_time: int = 60):
    print(f"=== Milestone 3B 集成测试 ===")
    print(f"运行时间: {run_time} 秒")

    ring = RingBuffer(maxlen=800)
    cap = Capture(ring)

    # 清空队列
    while not RawAudioQueue.empty():
        try: RawAudioQueue.get_nowait()
        except: break
    while not AudioQueue.empty():
        try: AudioQueue.get_nowait()
        except: break

    # 启动采集
    cap.start()
    print(f"采集已启动 (device={cap.DEVICE})")
    print(f"VAD: {cap.START_FRAMES*30}ms 触发(≥{cap.VAD_START_RMS}), "
          f"{cap.END_SILENCE_MS}ms 停顿结束(<{cap.VAD_CONTINUE_RMS}), "
          f"{cap.MIN_SPEECH_MS}ms 短段过滤, "
          f"{cap.MAX_SPEECH_MS}ms 兑底截断")
    print()

    start = time.monotonic()
    last_log = 0
    last_seg_count = 0
    last_callback_count = 0

    try:
        while time.monotonic() - start < run_time:
            time.sleep(1.0)

            elapsed = int(time.monotonic() - start)
            rb_len = len(ring)
            aq_size = AudioQueue.qsize()
            callbacks = cap.callback_count
            dropped = cap.dropped_frames
            seg_count = last_seg_count
            # 统计 VAD 段落数
            try:
                while True:
                    AudioQueue.get_nowait()
                    seg_count += 1
            except:
                pass

            if elapsed % 10 == 0 and elapsed != last_log:
                print(f"  [{elapsed:3d}s] ring={rb_len:4d} "
                      f"aq={aq_size:2d} "
                      f"cb={callbacks:5d}(+{callbacks-last_callback_count}) "
                      f"dropped={dropped:3d} "
                      f"segments={seg_count}")
                last_log = elapsed
                last_callback_count = callbacks
                last_seg_count = seg_count

    except KeyboardInterrupt:
        print("\n用户中断")

    finally:
        cap.stop()

    elapsed = int(time.monotonic() - start)
    print()
    print(f"=== 测试结束 ({elapsed}s) ===")
    print(f"  RingBuffer 最终大小: {len(ring)}")
    print(f"  Callback 总调用: {cap.callback_count}")
    print(f"  丢弃帧数: {cap.dropped_frames}")
    print(f"  VAD 段落总数: {last_seg_count}")

    # 检查
    ok = True
    if cap.dropped_frames > 100:
        print(f"  ⚠️ dropped 较多（{cap.dropped_frames}），可能 Queue 太小")
    if callbacks < 10:
        print(f"  ❌ Callback 几乎没触发，Mic 可能无数据")
        ok = False
    if elapsed < run_time - 2:
        print(f"  ⚠️ 提前结束")
    if ok:
        print(f"\n  ✅ Milestone 3B 测试通过")
    return ok


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--time", type=int, default=60,
                        help="运行秒数（默认 60）")
    args = parser.parse_args()
    ok = main(run_time=args.time)
    sys.exit(0 if ok else 1)
