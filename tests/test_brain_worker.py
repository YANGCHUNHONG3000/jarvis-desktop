"""Milestone 5 Brain Worker 验收测试"""
import sys; sys.path.insert(0, '.')
import time
import queue as q
from llm.worker import BrainWorker
from utils.payloads import RecognizedText, CancellationToken
from utils.queues import TextQueue, SentenceQueue

print("=== Milestone 5 Brain Worker 验收测试 ===")
print()

# 清空队列
for qq in [TextQueue, SentenceQueue]:
    while not qq.empty():
        try: qq.get_nowait()
        except: break

# 1. 初始状态
token = CancellationToken()
worker = BrainWorker(cancel_token=token)
assert not worker.running
assert worker.total_turns == 0
print("✅ BrainWorker 初始状态正确")

# 2. 启动
worker.start()
time.sleep(0.1)
assert worker.running
print("✅ BrainWorker 已启动")

# 3. 喂一条文本
print("发送测试文本到 DeepSeek...")
TextQueue.put_nowait(RecognizedText(
    text="你好",
    timestamp=time.monotonic(),
    conversation_id="test-001",
))

# 4. 等待结果
sentences = []
for _ in range(200):
    try:
        s = SentenceQueue.get_nowait()
        sentences.append(s)
    except q.Empty:
        pass
    if sentences:
        break
    time.sleep(0.1)

if sentences:
    print(f"✅ 收到 {len(sentences)} 句回复:")
    for s in sentences:
        print(f"   [{s.conversation_id}#{s.sentence_id}] \"{s.text}\" (last={s.is_last})")
else:
    print("⚠️  未收到回复（检查 DeepSeek API Key 和网络）")

# 5. 统计
print(f"\n   总轮次: {worker.total_turns}")

# 6. 停止
worker.stop()
assert not worker.running
print("✅ BrainWorker 已停止（走 CancellationToken）")
print()
print("=== Milestone 5 测试完成 ===")
