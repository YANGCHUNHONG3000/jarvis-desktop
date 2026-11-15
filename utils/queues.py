"""
queues.py — §6 Queue 定义 + §31 Queue Ownership
"""
import queue

from utils.payloads import (
    AudioSegment,
    RecognizedText,
    Sentence,
    PCMChunk,
    ControlMessage,
)

# ── §31 Queue Ownership ──

# Producer: Capture Callback  |  Consumer: Capture Worker      |  maxsize=100
RawAudioQueue: queue.Queue = queue.Queue(maxsize=100)

# Producer: Capture Worker    |  Consumer: ASR Worker          |  maxsize=2（防切段风暴）
# ASR_QUEUE_MAXSIZE=2：队列满时 _flush 的 put_nowait 抛 q.Full → drop（BACKPRESSURE_DROP），
# 绝不阻塞 PortAudio callback（红线）。ASR 单线程顺序消费 = ASR_MAX_IN_FLIGHT=1。
AudioQueue: queue.Queue = queue.Queue(maxsize=2)

# Producer: SpeakerVerify Worker  |  Consumer: ASR Worker        |  maxsize=5
VerifiedAudioQueue: queue.Queue = queue.Queue(maxsize=5)

# Producer: ASR Worker        |  Consumer: Brain Worker        |  maxsize=5
TextQueue: queue.Queue = queue.Queue(maxsize=5)

# Producer: Brain Worker / ResponseRenderer  |  Consumer: TTS Worker  |  maxsize=200
# 2026-08-06: 20→200。renderer 把长回复(如《出师表》793字)按标点一次性切成 27+ 句，
# 20 容量会让收尾 is_last 句被 put_nowait 丢(sentence_queue_full)→ TTS 等不到 is_last
# 触发 reply_input_timeout 中断。TTS 流式消费快，背压意义小，提到 200 容纳长回复。
SentenceQueue: queue.Queue = queue.Queue(maxsize=200)

# Producer: TTS Worker        |  Consumer: Player              |  maxsize=200
PCMQueue: queue.Queue = queue.Queue(maxsize=200)

# Producer: ConversationController  |  Consumer: All Workers   |  maxsize=100
ControlQueue: queue.Queue = queue.Queue(maxsize=100)
