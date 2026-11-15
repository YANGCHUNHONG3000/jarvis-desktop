"""
test_tts_aggregate.py — TTS Worker 流式契约单元测试（GPT 2026-08-05 tts_worker_reply_stream 版）

目标：验证同一逻辑回复可由一个或多个有界 Session 连续合成。

用假 Provider + 假 TTSStreamSession（不联网）；直接调 _stream_reply（同步方法），
不跑 _work_loop（长驻循环），避免死循环。

验收断言（对齐 README_APPLY 新契约）：
  - 短回复只用一个 Session
  - 长回复按自然边界拆成多个不超过上限的 Session
  - TTS_STARTED 恰好 1 次
  - 最终空 PCMChunk(is_last=True) 恰好 1 次
  - TTS_DONE 恰好 1 次
  - INTERRUPT（播放中途触发）→ 无终止 PCM、无 TTS_DONE、无 TTS_FAILED
"""
import sys, os, queue as q
import time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.payloads import Sentence, PCMChunk, CancellationToken, RuntimeEvent
from utils.queues import SentenceQueue, PCMQueue
from tts.worker import TTSWorker
from runtime.resume_checkpoint import ResumeCheckpoint


def _flush_queue(queue):
    while True:
        try:
            queue.get_nowait()
        except q.Empty:
            break


def _make_sentences(texts, conv="stream-test", id_base=0):
    """构造一段回复的句子列表，最后一句 is_last=True。"""
    return [
        Sentence(
            text=t,
            conversation_id=conv,
            sentence_id=id_base + i,
            is_last=(i == len(texts) - 1),
            interruptible=True,
        )
        for i, t in enumerate(texts)
    ]


class _FakeSession:
    """受控双工会话：get_audio 先吐 n 块 PCM，吐完置 finished。"""

    def __init__(self, audio_blocks=2, *, finished_when_drained=True,
                 auto_reset_after_drain=False):
        self._blocks = [b"\x00\x00" * 160 for _ in range(audio_blocks)]
        self._sent = []
        self._input_finished = False
        self._cancelled = False
        self.finish_input_calls = 0
        self.cancel_calls = 0
        self._finished_when_drained = finished_when_drained
        self._auto_reset = auto_reset_after_drain
        self.session_id = "fake-session-" + str(id(self))
        self.sent_texts = []
        self.call_log = []  # 记录 send_text/finish_input/cancel 调用顺序

    @property
    def input_finished(self):
        return self._input_finished

    @property
    def finished(self):
        # 音频吐完即结束
        return len(self._blocks) == 0

    def send_text(self, text):
        self._sent.append(text)
        self.sent_texts.append(text)
        self.call_log.append(("send", text))

    def finish_input(self):
        self._input_finished = True
        self.finish_input_calls += 1
        self.call_log.append(("finish",))

    def get_audio(self, timeout=0.0):
        if self._blocks:
            return self._blocks.pop(0)
        return None

    def cancel(self):
        self._cancelled = True
        self.cancel_calls += 1
        self.call_log.append(("cancel",))


class _RefillSession(_FakeSession):
    """吐完后可由外部手动补吐旧 PCM（模拟中断后延迟到达的旧音频，竞态测试用）。"""

    def __init__(self, audio_blocks=2):
        super().__init__(audio_blocks=audio_blocks, auto_reset_after_drain=False)
        self._drained_flag = False

    def get_audio(self, timeout=0.0):
        if self._blocks:
            return self._blocks.pop(0)
        self._drained_flag = True
        return None

    def refill(self, count=1):
        """注入 count 块旧 PCM，模拟延迟到达。"""
        self._drained_flag = False
        self._blocks.extend([b"\xEE\xEE" * 160 for _ in range(count)])


class _FakeProvider:
    """返回受控 Session；记录 start_stream 调用。"""

    def __init__(self, audio_blocks=2, on_first_get_audio=None):
        self.calls = 0
        self._sessions = [_FakeSession(audio_blocks=audio_blocks)
                          for _ in range(4)]  # 备足，防多开
        self._idx = 0
        self._on_first_get_audio = on_first_get_audio

    def start_stream(self, *, conversation_id, sentence_id):
        self.calls += 1
        s = self._sessions[self._idx]
        self._idx += 1
        return s


class _ReplayProvider(_FakeProvider):
    """按顺序吐出会话序列；可在多次 start_stream 间切换会话。"""

    def __init__(self, sessions):
        self.calls = 0
        self._sessions = list(sessions)
        self._idx = 0

    def start_stream(self, *, conversation_id, sentence_id):
        self.calls += 1
        s = self._sessions[min(self._idx, len(self._sessions) - 1)]
        self._idx += 1
        return s


class _FakeDispatcher:
    def __init__(self):
        self.events = []

    def broadcast(self, event, payload=None):
        self.events.append((event, payload))

    def register(self, listener):
        pass


def _events_of(disp, evt):
    return [e for e in disp.events if e[0] == evt]


def test_short_reply_uses_one_session():
    """完整短回复只建一个 Session，并保留全部文本。"""
    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()
    prov = _FakeProvider(audio_blocks=1)
    w = TTSWorker(provider=prov, dispatcher=disp)
    sentences = _make_sentences(["第一句。", "第二句。", "末句。"], id_base=0)
    SentenceQueue.put_nowait(sentences[0])
    SentenceQueue.put_nowait(sentences[1])
    SentenceQueue.put_nowait(sentences[2])
    w._stream_reply(w._get_next_sentence(timeout=0.5))

    assert prov.calls == 1, f"应只开 1 个 session，实际 {prov.calls}"
    assert "第一句" in "".join(prov._sessions[0]._sent), "首句应已 send_text"
    _flush_queue(PCMQueue)


def test_every_short_reply_is_fully_buffered_before_playback():
    """短回复完整缓存，不能因云端生成慢于播放而在句中断粮。"""
    class _ObservedSession(_FakeSession):
        def __init__(self):
            super().__init__(audio_blocks=2)
            self.calls = 0

        def get_audio(self, timeout=0.0):
            self.calls += 1
            if self._blocks:
                assert PCMQueue.qsize() == 0
            return super().get_audio(timeout=timeout)

    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()
    session = _ObservedSession()
    worker = TTSWorker(provider=_ReplayProvider([session]), dispatcher=disp)
    worker._completed_streams = 1  # 后续短回复也必须完整缓冲
    SentenceQueue.put_nowait(_make_sentences(["你好。"])[0])

    worker._stream_reply(worker._get_next_sentence(timeout=0.5))

    items = [PCMQueue.get_nowait() for _ in range(PCMQueue.qsize())]
    assert [len(item.data) for item in items if item.data] == [320, 320]
    assert items[-1].is_last
    assert len(_events_of(disp, RuntimeEvent.TTS_STARTED)) == 1


def test_first_short_reply_is_fully_buffered_before_playback():
    """首次短回应完整缓存，避开火山首块后长时间断粮造成的开场结巴。"""
    class _ObservedSession(_FakeSession):
        def __init__(self):
            super().__init__(audio_blocks=3)
            self.calls = 0

        def get_audio(self, timeout=0.0):
            self.calls += 1
            if self._blocks:
                assert PCMQueue.qsize() == 0
            return super().get_audio(timeout=timeout)

    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()
    session = _ObservedSession()
    worker = TTSWorker(provider=_ReplayProvider([session]), dispatcher=disp)
    SentenceQueue.put_nowait(_make_sentences(["你好，先生。"])[0])

    worker._stream_reply(worker._get_next_sentence(timeout=0.5))

    items = [PCMQueue.get_nowait() for _ in range(PCMQueue.qsize())]
    assert [len(item.data) for item in items if item.data] == [320, 320, 320]
    assert items[-1].is_last
    assert worker._completed_streams == 1


def test_interrupt_resume_uses_player_rendered_boundary():
    """继续播报从实际播完的自然段边界恢复，部分段允许安全重复。"""
    worker = TTSWorker(provider=_FakeProvider(), dispatcher=_FakeDispatcher())
    worker._active_epoch = 3
    worker._active_interruptible = True
    worker._active_segments = ["第一段。", "第二段。", "第三段。"]
    worker._active_segment_pcm_bytes = [100, 200, 300]

    worker.on_control_event(
        RuntimeEvent.INTERRUPT,
        {"conversation_id": "resume-test", "played_pcm_bytes": 250},
    )

    # 第一段完整播完；第二段只播了一部分，因此从第二段安全重播。
    resumed = worker.take_resume_sentences("resume-new")
    assert [item.text for item in resumed] == ["第二段。", "第三段。"]
    assert [item.is_last for item in resumed] == [False, True]
    assert all(item.conversation_id == "resume-new" for item in resumed)
    assert not worker.has_resume


def test_previous_task_resume_uses_saved_cursor_not_regenerated_text():
    worker = TTSWorker(provider=_FakeProvider(), dispatcher=_FakeDispatcher())
    story = ResumeCheckpoint(
        ("故事从听到的位置继续。", "故事结尾。"), "task-story")
    recitation = ResumeCheckpoint(("出师表剩余部分。",), "task-recitation")
    worker._resume_store.save(story)
    worker._resume_store.supersede("task-recitation")
    worker._resume_store.save(recitation)

    resumed = worker.take_previous_resume_sentences("resume-story")

    assert [item.text for item in resumed] == list(story.segments)
    assert all(item.conversation_id == "resume-story" for item in resumed)
    assert worker.has_previous_resume  # 当前《出师表》已换入上一层，可再返回
    assert not worker.has_resume


def test_reply_uses_one_session_and_emits_once():
    """多句同回复共用 1 Session，仅 is_last 时 finish_input，各事件恰好 1 次。"""
    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()
    prov = _FakeProvider(audio_blocks=3)
    w = TTSWorker(provider=prov, dispatcher=disp)
    sentences = _make_sentences(["第一句。", "第二句。", "第三句。", "末句。"], id_base=0)
    for s in sentences:
        SentenceQueue.put_nowait(s)
    w._stream_reply(w._get_next_sentence(timeout=0.5))

    session = prov._sessions[0]
    # 同回复共用 1 Session
    assert prov.calls == 1, f"应共用 1 session，实际 {prov.calls}"
    # 结尾 is_last 触发 finish_input
    assert session._input_finished, "is_last 应触发 finish_input"
    # TTS_STARTED 恰好 1 次
    assert len(_events_of(disp, RuntimeEvent.TTS_STARTED)) == 1
    # TTS_DONE 恰好 1 次
    assert len(_events_of(disp, RuntimeEvent.TTS_DONE)) == 1
    # PCMQueue = 3 音频块 + 1 终止 is_last
    n = PCMQueue.qsize()
    items = [PCMQueue.get_nowait() for _ in range(n)]
    assert sum(1 for c in items if not c.is_last and c.data) == 3, \
        f"应 3 个音频块，实际 {sum(1 for c in items if not c.is_last and c.data)}"
    terminals = [c for c in items if c.is_last]
    assert len(terminals) == 1 and terminals[0].data == b"", \
        f"应恰好 1 个空终止 is_last，实际 {len(terminals)}"
    _flush_queue(PCMQueue)


def test_interrupt_emits_no_terminal_or_done():
    """播放中途 INTERRUPT → 无终止 PCM、无 TTS_DONE、无 TTS_FAILED。"""
    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()

    # 在 Session 第一次 get_audio 时触发 INTERRUPT：此刻 context.epoch 已固定，
    # on_control_event 会 output_epoch+=1 → 下一轮 _stream_interrupted 为 True。
    def _interrupt_on_audio(session, worker):
        worker.on_control_event(
            RuntimeEvent.INTERRUPT, {"conversation_id": "stream-test"}
        )

    # 用包装：fake get_audio 首次吐块前触发中断
    class _InterruptSession(_FakeSession):
        def __init__(self, worker):
            super().__init__(audio_blocks=3)
            self._worker = worker

        def get_audio(self, timeout=0.0):
            if self._worker is not None:
                w, self._worker = self._worker, None
                w.on_control_event(
                    RuntimeEvent.INTERRUPT, {"conversation_id": "stream-test"}
                )
            return super().get_audio(timeout=timeout)

    class _InterruptProvider(_FakeProvider):
        def __init__(self, worker):
            self.calls = 0
            self.worker = worker

        def start_stream(self, *, conversation_id, sentence_id):
            self.calls += 1
            return _InterruptSession(self.worker)

    w = TTSWorker(provider=_InterruptProvider(None), dispatcher=disp)
    # 回调里需要 worker 引用，构造后补上
    w._provider.worker = w

    sentences = _make_sentences(["第一句。", "末句。"], id_base=0)
    for s in sentences:
        SentenceQueue.put_nowait(s)
    w._stream_reply(w._get_next_sentence(timeout=0.5))

    # 中断后：无 TTS_DONE、无 TTS_FAILED、PCMQueue 无终止 is_last
    assert len(_events_of(disp, RuntimeEvent.TTS_DONE)) == 0, "中断后不得有 TTS_DONE"
    assert len(_events_of(disp, RuntimeEvent.TTS_FAILED)) == 0, "中断后不得有 TTS_FAILED"
    n = PCMQueue.qsize()
    items = [PCMQueue.get_nowait() for _ in range(n)]
    assert not any(c.is_last for c in items), "中断后不得有终止 is_last PCM"
    _flush_queue(PCMQueue)


def test_check_interrupt_stays_false_without_explicit():
    """回归：无显式 INTERRUPT 时 _stream_interrupted 恒 False。"""
    _flush_queue(SentenceQueue)
    w = TTSWorker(provider=_FakeProvider())
    assert w._stream_interrupted(w._new_context(Sentence(
        text="x", conversation_id="c", sentence_id=0, is_last=True,
        interruptible=True,
    ))) is False


def test_text_sent_before_finish_input():
    """文本必须先 send_text，再 finish_input。

    用 call_log 断言时序：首句的 ("send", 首句) 必须出现在任何 ("finish",)
    之前——证明 worker 不等 is_last 就启动，且不会偷懒到最后才一次性启动。
    """
    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()
    s = _FakeSession(audio_blocks=1)
    prov = _ReplayProvider([s])
    w = TTSWorker(provider=prov, dispatcher=disp)
    sentences = _make_sentences(["首句甲。", "末句乙。"], id_base=0)
    for x in sentences:
        SentenceQueue.put_nowait(x)
    w._stream_reply(w._get_next_sentence(timeout=0.5))

    calls = s.call_log
    send_ops = [i for i, c in enumerate(calls) if c[0] == "send"]
    finish_ops = [i for i, c in enumerate(calls) if c[0] == "finish"]
    assert send_ops, "应有 send_text 调用"
    assert finish_ops, "末句是 last 应触发 finish_input"
    # 首句 send 必须早于任何 finish_input
    assert send_ops[0] < finish_ops[0], \
        "finish_input 先于首句 send_text，说明实现偷懒等 last"
    # 明确首句文本已发送
    assert s.sent_texts[0].startswith("首句甲"), f"首句应先发，实际 {s.sent_texts}"
    _flush_queue(PCMQueue)


def test_eos_after_last_audio_and_session_finished():
    """补强2：最终 EOS(terminal is_last) 必须晚于最后一块音频与 SessionFinished。

    断言 PCMQueue 末尾是空终止 is_last，且其前全是非终止音频块。
    """
    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()
    prov = _FakeProvider(audio_blocks=2)
    w = TTSWorker(provider=prov, dispatcher=disp)
    sentences = _make_sentences(["第一句。", "末句。"], id_base=0)
    for x in sentences:
        SentenceQueue.put_nowait(x)
    w._stream_reply(w._get_next_sentence(timeout=0.5))

    n = PCMQueue.qsize()
    items = [PCMQueue.get_nowait() for _ in range(n)]
    assert items, "应有 PCM 输出"
    # 最后一个必须是空终止 is_last
    assert items[-1].is_last and items[-1].data == b"", \
        "队列末尾必须是空终止 EOS"
    # 前面全是非终止音频
    assert all(not c.is_last for c in items[:-1]), \
        "EOS 之前不得有其他终止块"
    assert any(c.data and not c.is_last for c in items), "应有非空音频块"
    # EOS 出现时 session 已 finished（worker 只在 finished 后写 terminal）
    assert prov._sessions and len(
        [c for c in items if c.data]
    ) >= 1, "应有至少一条 PCM 音频"
    _flush_queue(PCMQueue)


def test_interrupt_blocks_stale_pcm_via_epoch():
    """补强3：中断后延迟到达的旧 PCM 必须被 epoch 拦截，不入队。

    INTERRUPT → _output_epoch+=1 → session.cancel()；随后 session 又
    refill 旧 PCM，但 worker 已中断，旧 PCM 不得写入 PCMQueue。
    """
    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()

    class _InterruptRefillSession(_RefillSession):
        def __init__(self, worker):
            super().__init__(audio_blocks=3)
            self._worker = worker

        def get_audio(self, timeout=0.0):
            d = super().get_audio(timeout=timeout)
            return d

    class _Provider(_FakeProvider):
        def __init__(self, worker):
            self.calls = 0
            self.worker_hook = worker
            self.session_ref = None

        def start_stream(self, *, conversation_id, sentence_id):
            self.calls += 1
            s = _InterruptRefillSession(self.worker_hook)
            self.session_ref = s
            return s

    w = TTSWorker(provider=None, dispatcher=disp)
    prov = _Provider(w)
    w._provider = prov

    sentences = _make_sentences(["第一句。", "末句。"], id_base=0)
    for x in sentences:
        SentenceQueue.put_nowait(x)

    # 首次 get_audio 时触发中断：epoch+1 → session.cancel
    orig_get = _InterruptRefillSession.get_audio
    def _wrap(self, timeout=0.0):
        r = orig_get(self, timeout=timeout)
        if not getattr(self, "_interrupted", False):
            self._interrupted = True
            w.on_control_event(
                RuntimeEvent.INTERRUPT, {"conversation_id": "stream-test"}
            )
            # 中断后注入旧 PCM，模拟延迟到达
            self.refill(2)
        return r
    _InterruptRefillSession.get_audio = _wrap

    w._stream_reply(w._get_next_sentence(timeout=0.5))

    ses = prov.session_ref
    assert ses.cancel_calls >= 1, "中断应触发 session.cancel()"
    n = PCMQueue.qsize()
    items = [PCMQueue.get_nowait() for _ in range(n)]
    # 任何 PCM 都不得含旧 PCM 哨兵字节 \xEE\xEE
    assert not any(b"\xee\xee" in c.data for c in items), \
        "旧 PCM 必须被 epoch 拦截，不得入队"
    # 中断后无 TTS_DONE、无 TTS_FAILED、无终止
    assert len(_events_of(disp, RuntimeEvent.TTS_DONE)) == 0
    assert len(_events_of(disp, RuntimeEvent.TTS_FAILED)) == 0
    assert not any(c.is_last for c in items)
    _flush_queue(PCMQueue)


def test_two_replies_isolated():
    """补强4：连续两个回复隔离（session 边界保护）。

    Reply A(0,1,last) + Reply B(0,last)：start_stream==2、各 Session
    finish_input==1、A 文本不进 B、B 文本不进 A、两次 TTS_DONE。
    """
    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()
    sa = _FakeSession(audio_blocks=2)
    sb = _FakeSession(audio_blocks=1)
    prov = _ReplayProvider([sa, sb])
    w = TTSWorker(provider=prov, dispatcher=disp)

    # Reply A: conv="convA"，3 句（末句 last）
    a = _make_sentences(["A一。", "A二。", "A末。"], conv="convA", id_base=0)
    for x in a:
        SentenceQueue.put_nowait(x)
    w._stream_reply(w._get_next_sentence(timeout=0.5))

    # Reply B: conv="convB"，2 句（末句 last）
    b = _make_sentences(["B一。", "B末。"], conv="convB", id_base=0)
    for x in b:
        SentenceQueue.put_nowait(x)
    w._stream_reply(w._get_next_sentence(timeout=0.5))

    assert prov.calls == 2, f"应开 2 session，实际 {prov.calls}"
    # A 文本全在 sa，B 文本全在 sb，互不串
    a_text = "".join(sa.sent_texts)
    b_text = "".join(sb.sent_texts)
    assert "A一" in a_text and "A末" in a_text, f"A 文本应进 sessionA：{a_text}"
    assert not any(t in a_text for t in ["B一", "B末"]), "A 不该含 B 文本"
    assert "B一" in b_text and "B末" in b_text, f"B 文本应进 sessionB：{b_text}"
    assert not any(t in b_text for t in ["A一", "A末"]), "B 不该含 A 文本"
    # 各 session finish_input 恰 1 次
    assert sa.finish_input_calls == 1, f"sessionA finish_input 应 1 次，实际 {sa.finish_input_calls}"
    assert sb.finish_input_calls == 1, f"sessionB finish_input 应 1 次，实际 {sb.finish_input_calls}"
    # 两次 TTS_DONE
    assert len(_events_of(disp, RuntimeEvent.TTS_DONE)) == 2, \
        "两个回复应各 TTS_DONE 1 次"
    _flush_queue(PCMQueue)


# ---------------------------------------------------------------------------
# GPT 2026-08-06 超时修复验收：last_audio_ts 进度续期 + idle/hard timeout
# ---------------------------------------------------------------------------

class _SlowFinishSession(_FakeSession):
    """持续吐音频，但 finished 由外部显式控制（模拟长文本服务端慢慢产完）。

    get_audio 每次吐一块后 sleep step，凑足 n_blocks 块后把 _done 置 True。
    """

    def __init__(self, n_blocks=6, step=0.05):
        super().__init__(audio_blocks=n_blocks, finished_when_drained=False)
        self._step = step
        self._remaining = n_blocks
        self._done = False

    def _finish_now(self):
        self._done = True

    def get_audio(self, timeout=0.0):
        if self._done or self._remaining <= 0:
            return None
        time.sleep(self._step)  # 模拟服务端产音频耗时
        if self._remaining <= 0:
            return None
        self._remaining -= 1
        if self._remaining <= 0:
            self._done = True
        return b"\x00\x00" * 160

    @property
    def finished(self):
        return self._done


class _IdleHangSession(_FakeSession):
    """吐一次音频后永不 finished（模拟尾部卡死/服务端补发 SessionFinished 失败）。"""

    def __init__(self):
        super().__init__(audio_blocks=1)
        self._already = False
        self._always_false = True

    @property
    def finished(self):
        return False  # 永远不结束


def test_long_stream_survives_old_20s_budget(monkeypatch):
    """长文本持续产音频超过旧 20s 预算仍成功完成。

    monkeypatch 缩短 idle/hard：idle=0.10s，hard=1.00s。Session 每 0.05s
    吐一块共 0.30s（>0.10s 旧 idle 基准，证明是 last_audio_ts 续期救的）。
    断言：无 TTS_FAILED、1 次 TTS_DONE、1 个最终空 EOS。
    """
    import tts.worker as worker_mod
    monkeypatch.setattr(worker_mod, "SESSION_FINISH_IDLE_TIMEOUT_SECONDS", 0.10)
    monkeypatch.setattr(worker_mod, "SESSION_FINISH_HARD_TIMEOUT_SECONDS", 1.00)

    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()

    class _Prov(_FakeProvider):
        def __init__(self):
            self.calls = 0
            self.session = _SlowFinishSession(n_blocks=6, step=0.05)

        def start_stream(self, *, conversation_id, sentence_id):
            self.calls += 1
            return self.session

    prov = _Prov()
    w = TTSWorker(provider=prov, dispatcher=disp)
    sentences = _make_sentences(["长故事一号。", "长故事末句。"], id_base=0)
    for s in sentences:
        SentenceQueue.put_nowait(s)
    w._stream_reply(w._get_next_sentence(timeout=0.5))

    assert len(_events_of(disp, RuntimeEvent.TTS_FAILED)) == 0, \
        "持续产音频期间不得因 idle/hard 被误杀"
    assert len(_events_of(disp, RuntimeEvent.TTS_DONE)) == 1, "应恰好 1 次 TTS_DONE"
    assert prov.session.cancel_calls == 0, "正常完成不得调用 session.cancel()"
    n = PCMQueue.qsize()
    items = [PCMQueue.get_nowait() for _ in range(n)]
    assert items and items[-1].is_last and items[-1].data == b"", \
        "末尾必须是空终止 EOS"
    _flush_queue(PCMQueue)


def test_audio_idle_without_finish_hits_idle_timeout(monkeypatch):
    """音频已停但 SessionFinished 一直不来 → 触发 idle timeout。

    idle=0.10s。Session 吐 1 块音频后既不吐也不 finished。断言：
    session.cancel_calls==1、TTS_FAILED reason=timeout、无 TTS_DONE、无 EOS。
    """
    import tts.worker as worker_mod
    monkeypatch.setattr(worker_mod, "SESSION_FINISH_IDLE_TIMEOUT_SECONDS", 0.10)
    monkeypatch.setattr(worker_mod, "SESSION_FINISH_HARD_TIMEOUT_SECONDS", 5.00)

    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()

    class _Prov(_FakeProvider):
        def __init__(self):
            self.calls = 0
            self.session = _IdleHangSession()

        def start_stream(self, *, conversation_id, sentence_id):
            self.calls += 1
            return self.session

    prov = _Prov()
    w = TTSWorker(provider=prov, dispatcher=disp)
    sentences = _make_sentences(["某句。", "末句。"], id_base=0)
    for s in sentences:
        SentenceQueue.put_nowait(s)

    w._stream_reply(w._get_next_sentence(timeout=0.5))

    assert prov.session.cancel_calls == 1, "idle timeout 应触发 session.cancel()"
    failed = _events_of(disp, RuntimeEvent.TTS_FAILED)
    assert len(failed) == 1, "未收到 SessionFinished 必须明确 TTS_FAILED"
    assert failed[0][1]["reason"] == "timeout"
    assert len(_events_of(disp, RuntimeEvent.TTS_DONE)) == 0, \
        "部分音频不得伪装成完整 TTS_DONE"
    _flush_queue(PCMQueue)


def test_long_reply_uses_bounded_sessions_and_one_logical_eos():
    """长回复拆成有界 Session，对外仍只有一次 DONE/EOS。"""
    import tts.worker as worker_mod

    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()
    sessions = [_FakeSession(audio_blocks=1) for _ in range(12)]
    prov = _ReplayProvider(sessions)
    w = TTSWorker(provider=prov, dispatcher=disp)
    original = "甲" * 250
    sentence = Sentence(
        text=original,
        conversation_id="long-reply",
        sentence_id=0,
        is_last=True,
        interruptible=True,
    )
    SentenceQueue.put_nowait(sentence)
    w._stream_reply(w._get_next_sentence(timeout=0.5))

    used = sessions[:prov.calls]
    texts = ["".join(session.sent_texts) for session in used]
    assert prov.calls == len(texts)
    assert len(texts) >= 5
    assert len(texts[0]) <= worker_mod.FIRST_SEGMENT_MAX_CHARS
    assert all(0 < len(text) <= worker_mod.TEXT_FRAGMENT_MAX_CHARS for text in texts)
    assert "".join(texts) == original
    assert all(session.finish_input_calls == 1 for session in used)
    assert len(_events_of(disp, RuntimeEvent.TTS_STARTED)) == 1
    assert len(_events_of(disp, RuntimeEvent.TTS_DONE)) == 1
    items = [PCMQueue.get_nowait() for _ in range(PCMQueue.qsize())]
    assert sum(1 for item in items if item.is_last) == 1
    assert items[-1].is_last and items[-1].data == b""


def test_voice_sized_chinese_reply_uses_natural_bounded_segments():
    """Ordinary voice replies should activate parallel prefetch too."""
    import tts.worker as worker_mod

    text = (
        "你还有四件未完成的事：整理桌面、整理电脑桌面、"
        "喝水和验收测试。其中四件提醒已经播报。"
    )
    sentences = [Sentence(
        text=text,
        conversation_id="voice-query",
        sentence_id=0,
        is_last=True,
        interruptible=True,
    )]

    segments = TTSWorker._build_bounded_segments(sentences)

    assert len(segments) >= 2
    assert "".join(segments) == text
    assert all(
        len(segment) <= worker_mod.TEXT_FRAGMENT_MAX_CHARS
        for segment in segments
    )
    assert segments[0][-1] in "：，、。！？；"


def test_later_segment_timeout_fails_whole_reply_without_done(monkeypatch):
    """前段有音频也不能掩盖后段未完成：整次回复必须失败。"""
    import tts.worker as worker_mod
    monkeypatch.setattr(worker_mod, "SESSION_FINISH_IDLE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(worker_mod, "SESSION_FINISH_HARD_TIMEOUT_SECONDS", 1.0)

    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()
    good = _FakeSession(audio_blocks=1)
    hung = _IdleHangSession()
    prov = _ReplayProvider([good, hung])
    w = TTSWorker(provider=prov, dispatcher=disp)
    SentenceQueue.put_nowait(Sentence(
        text="甲" * 50,
        conversation_id="partial-failure",
        sentence_id=0,
        is_last=True,
        interruptible=True,
    ))
    w._stream_reply(w._get_next_sentence(timeout=0.5))

    assert prov.calls == 2
    assert hung.cancel_calls == 1
    assert len(_events_of(disp, RuntimeEvent.TTS_FAILED)) == 1
    assert len(_events_of(disp, RuntimeEvent.TTS_DONE)) == 0


def test_parallel_prefetch_preserves_segment_order_and_single_eos(monkeypatch):
    """并行合成可乱序完成，但 PCM 必须按原文段序输出。"""
    import threading

    class _TaggedSession(_FakeSession):
        def __init__(self, tag, delay):
            super().__init__(audio_blocks=0)
            self._blocks = [tag, tag]
            self._delay = delay

        def get_audio(self, timeout=0.0):
            if self._delay:
                time.sleep(self._delay)
                self._delay = 0
            return super().get_audio(timeout=timeout)

    class _ParallelProvider:
        supports_parallel_streams = True

        def __init__(self):
            self._lock = threading.Lock()
            self._index = 0
            self.sessions = [
                _TaggedSession(b"A", 0.02),
                _TaggedSession(b"B", 0.00),
                _TaggedSession(b"C", 0.01),
                _TaggedSession(b"D", 0.00),
            ]

        def start_stream(self, *, conversation_id, sentence_id):
            name = threading.current_thread().name
            index = int(name.rsplit("-", 1)[1]) - 1
            return self.sessions[index]

    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()
    provider = _ParallelProvider()
    worker = TTSWorker(provider=provider, dispatcher=disp)
    SentenceQueue.put_nowait(Sentence(
        text="甲" * 100,
        conversation_id="parallel-order",
        sentence_id=0,
        is_last=True,
        interruptible=True,
    ))
    worker._stream_reply(worker._get_next_sentence(timeout=0.5))

    items = [PCMQueue.get_nowait() for _ in range(PCMQueue.qsize())]
    assert [item.data for item in items if item.data] == [
        b"A", b"A", b"B", b"B", b"C", b"C", b"D", b"D"
    ]
    assert sum(1 for item in items if item.is_last) == 1
    assert len(_events_of(disp, RuntimeEvent.TTS_STARTED)) == 1
    assert len(_events_of(disp, RuntimeEvent.TTS_DONE)) == 1


def test_parallel_prefetch_completes_initial_window_before_playback():
    """初始并行窗口是真正的连续播放缓冲，不允许首段先偷跑。"""
    import threading

    playback_opened = threading.Event()

    class _ObservedSession(_FakeSession):
        def __init__(self, tag, gate=None):
            super().__init__(audio_blocks=0)
            self._blocks = [tag]
            self._gate = gate

        def get_audio(self, timeout=0.0):
            if self._gate is not None and self._blocks:
                assert not playback_opened.is_set()
                self._gate.wait(timeout=0.2)
            return super().get_audio(timeout=timeout)

    gate = threading.Event()

    class _ParallelProvider:
        supports_parallel_streams = True

        def __init__(self):
            self.sessions = [
                _ObservedSession(b"A"),
                _ObservedSession(b"B", gate),
                _ObservedSession(b"C"),
            ]

        def start_stream(self, *, conversation_id, sentence_id):
            index = int(threading.current_thread().name.rsplit("-", 1)[1]) - 1
            if index == 2:
                gate.set()
            return self.sessions[index]

    class _ObservedDispatcher(_FakeDispatcher):
        def broadcast(self, event, payload=None):
            if event == RuntimeEvent.TTS_STARTED:
                assert all(session.finished for session in provider.sessions)
                playback_opened.set()
            super().broadcast(event, payload)

    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    provider = _ParallelProvider()
    worker = TTSWorker(provider=provider, dispatcher=_ObservedDispatcher())
    SentenceQueue.put_nowait(Sentence(
        text="甲" * 150,
        conversation_id="initial-window-buffer",
        sentence_id=0,
        is_last=True,
        interruptible=True,
    ))

    worker._stream_reply(worker._get_next_sentence(timeout=0.5))

    assert playback_opened.is_set()
    _flush_queue(PCMQueue)


def test_parallel_prefetch_failure_cancels_sibling_sessions():
    """一段失败时必须取消仍在等待的并行 Session，不能泄漏到下一回复。"""
    import threading

    class _FailingSession(_FakeSession):
        @property
        def finished(self):
            return False

        def get_audio(self, timeout=0.0):
            raise RuntimeError("controlled segment failure")

    class _BlockingSession(_FakeSession):
        def __init__(self):
            super().__init__(audio_blocks=0)
            self.cancelled = threading.Event()

        @property
        def finished(self):
            return False

        def get_audio(self, timeout=0.0):
            self.cancelled.wait(timeout=0.05)
            return None

        def cancel(self):
            super().cancel()
            self.cancelled.set()

    class _ParallelProvider:
        supports_parallel_streams = True

        def __init__(self):
            self.sessions = [
                _FailingSession(audio_blocks=0),
                _BlockingSession(),
                _BlockingSession(),
            ]

        def start_stream(self, *, conversation_id, sentence_id):
            name = threading.current_thread().name
            return self.sessions[int(name.rsplit("-", 1)[1]) - 1]

    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    provider = _ParallelProvider()
    worker = TTSWorker(provider=provider, dispatcher=_FakeDispatcher())
    SentenceQueue.put_nowait(Sentence(
        text="甲" * 150,
        conversation_id="parallel-failure",
        sentence_id=0,
        is_last=True,
        interruptible=True,
    ))

    worker._stream_reply(worker._get_next_sentence(timeout=0.5))

    assert all(session.cancel_calls >= 1 for session in provider.sessions[1:])


def test_interrupt_not_delayed_by_timeouts(monkeypatch):
    """Session 持续产音频期间 INTERRUPT 立即生效，不被 idle/hard 延迟。"""
    import tts.worker as worker_mod
    monkeypatch.setattr(worker_mod, "SESSION_FINISH_IDLE_TIMEOUT_SECONDS", 0.10)
    monkeypatch.setattr(worker_mod, "SESSION_FINISH_HARD_TIMEOUT_SECONDS", 1.00)

    _flush_queue(SentenceQueue)
    _flush_queue(PCMQueue)
    disp = _FakeDispatcher()

    class _IntSession(_SlowFinishSession):
        def __init__(self, worker):
            super().__init__(n_blocks=100, step=0.005)  # 持续产
            self._worker = worker

        def get_audio(self, timeout=0.0):
            if self._worker is not None:
                w, self._worker = self._worker, None
                w.on_control_event(
                    RuntimeEvent.INTERRUPT, {"conversation_id": "stream-test"}
                )
            return super().get_audio(timeout=timeout)

    class _Prov(_FakeProvider):
        def __init__(self, worker):
            self.calls = 0
            self.session = _IntSession(worker)

        def start_stream(self, *, conversation_id, sentence_id):
            self.calls += 1
            return self.session

    w = TTSWorker(provider=None, dispatcher=disp)
    prov = _Prov(w)
    w._provider = prov
    sentences = _make_sentences(["A。", "B。", "末句。"], id_base=0)
    for s in sentences:
        SentenceQueue.put_nowait(s)
    w._stream_reply(w._get_next_sentence(timeout=0.5))

    assert prov.session.cancel_calls >= 1, "中断应立即 session.cancel()"
    assert len(_events_of(disp, RuntimeEvent.TTS_DONE)) == 0, "中断不得 TTS_DONE"
    assert len(_events_of(disp, RuntimeEvent.TTS_FAILED)) == 0, "中断不得 TTS_FAILED"
    n = PCMQueue.qsize()
    items = [PCMQueue.get_nowait() for _ in range(n)]
    assert not any(c.is_last for c in items), "中断后不得有终止 EOS"
    _flush_queue(PCMQueue)
