"""Milestone 6C TTS Worker 验收测试"""
import sys; sys.path.insert(0, '.')
import time
import queue as q
from tts.worker import TTSWorker
from utils.payloads import Sentence, CancellationToken
from utils.queues import SentenceQueue, PCMQueue

print("=== Milestone 6C TTS Worker 验收测试 ===")
print()

# 清空队列
for qq in [SentenceQueue, PCMQueue]:
    while not qq.empty():
        try: qq.get_nowait()
        except: break

# 1. 启动
token = CancellationToken()
worker = TTSWorker(cancel_token=token)
assert not worker.running
worker.start()
time.sleep(0.1)
assert worker.running
print("✅ TTS Worker 已启动")

# 2. 喂一个句子
print("发送句子到 TTS...")
SentenceQueue.put_nowait(Sentence(
    text="你好，我是贾维斯。今天天气不错。",
    conversation_id="test-tts-001",
    sentence_id=0,
    is_last=True,
))

# 3. 等待 PCMChunk
chunks = []
for _ in range(500):
    try:
        chunk = PCMQueue.get_nowait()
        chunks.append(chunk)
    except q.Empty:
        pass
    if chunks and chunks[-1].is_last:
        break
    time.sleep(0.1)

if chunks:
    print(f"✅ 收到 {len(chunks)} 个 PCMChunk:")
    total_bytes = sum(len(c.data) for c in chunks)
    for c in chunks:
        print(f"   [conv={c.conversation_id} sent#{c.sentence_id} "
              f"chunk#{c.chunk_index}] {len(c.data)} bytes is_last={c.is_last}")
    print(f"   总计: {total_bytes} bytes PCM")
else:
    print("⚠️  未收到 PCMChunk（检查火山 TTS 网络和配置）")

# 4. 统计
print(f"\n   总句子: {worker.total_sentences}")

# 5. 停止
worker.stop()
assert not worker.running
print("✅ TTS Worker 已停止（CancellationToken）")
print()
print("=== Milestone 6C 测试完成 ===")
