"""
run_with_speaker.py — Jarvis Runtime + 声纹验证 (M16 Scheduler)

在 VAD 和 ASR 之间插入 SpeakerVerify Worker：
  Capture → VAD → AudioQueue → [SpeakerVerify] → VerifiedAudioQueue → ASR

Control Plane 使用 ControlDispatcher (RFC-001)：
  - 所有 Worker 注册为 ControlListener
  - 事件通过 Dispatcher 广播，不依赖 ControlQueue 的多消费者

已集成 M16 Agent Scheduler（brain/scheduler.py）：
  - 多 Task 排队 / 后台运行 / Voice 独占
  - 仅当 Controller 处于 LISTENING 状态时才接受新 Task
  - 自然支持打断：VAD 触发后 Controller 回到 LISTENING → 新输入直接投递
"""
import sys; sys.path.insert(0, '.')
import time
import threading
import queue as q
import re
from collections import deque
from config import INPUT_DEVICE_NAME, INPUT_DEVICE_INDEX
from audio.ringbuffer import RingBuffer
from audio.capture import Capture
from audio.player import PCMPlayer
from audio.playback_buffer import PlaybackBuffer
from audio.echo.webrtc import WebRTCBackend
from utils.payloads import CancellationToken, RuntimeEvent
from utils.logger import get_logger
from utils.queues import AudioQueue, SentenceQueue, TextQueue, PCMQueue
from runtime.barge_recovery import BargeRecoveryGuard

logger = get_logger("run_with_speaker")


def _notification_gate_ready(agent, controller, player) -> bool:
    """提醒只有在完整语音通道空闲且整批可入队时才允许启动。"""
    batch_size = agent.next_notification_size()
    free_slots = SentenceQueue.maxsize - SentenceQueue.qsize()
    return bool(
        batch_size > 0
        and controller.is_listening
        and not agent.has_voice()
        and SentenceQueue.empty()
        and PCMQueue.empty()
        and not player.is_playing
        and player.is_batch_idle
        and free_slots >= batch_size
    )


def _barge_followup_intent(text: str) -> str:
    """Classify only the three deterministic post-interrupt actions."""
    clean = re.sub(r"[\s，。！？、,.!?]", "", text or "")
    # A continuation verb plus an explicit target is not transport control.
    # It needs conversational reference resolution (for example, after
    # interrupting a recitation: "接着讲刚才那个故事"). Sending that straight
    # to the one-level TTS resume slot would resume only the latest paused
    # audio and bypass the Brain's session history.
    if any(reference in clean for reference in (
        "故事", "前面的", "前边的", "之前的", "先前的",
        "刚才那个", "刚刚那个", "上一个", "最开始", "原来的",
    )):
        return "previous"
    if any(token in clean for token in (
        "继续", "接着", "往下", "续上", "接下去", "没事了你接着",
    )):
        return "resume"
    if any(token in clean for token in (
        "停止", "停下", "停一下", "等一下", "先停", "暂停",
        "别说", "别背", "不用了", "静默", "安静",
    )):
        return "stop"
    if clean in ("贾维斯", "小维斯", "维斯", "在吗", "喂", "哎"):
        return "wake"
    return "replace"


def _promote_verified_barge(controller, recognized) -> bool:
    """Turn an owner-verified, non-empty ASR result into a physical interrupt.

    The caller keeps ``recognized`` in a local pending buffer. Re-enqueuing it
    into TextQueue is unsafe: an ASR producer can refill the bounded queue
    between ``get_nowait`` and ``put_nowait``, raising ``queue.Full`` in the
    main Runtime thread.
    """
    if not recognized.barge_candidate or not recognized.text.strip():
        return False
    controller.on_vad_trigger()
    return True


def _take_text_while_speaking(controller, text_queue):
    """Take one pending text into the main loop's local ownership.

    No item is put back into the bounded queue.  This makes an ASR refill
    between dequeue and interrupt harmless and preserves exactly-once
    processing after the Controller returns to LISTENING.
    """
    try:
        recognized = text_queue.get_nowait()
    except q.Empty:
        return None
    _promote_verified_barge(controller, recognized)
    return recognized


class _AcceptanceTextInjector:
    """仅验收用、默认关闭的文本注入口（替代 ASR→TextQueue 产物）。

    当环境变量 JARVIS_ACCEPTANCE_TEXT_INPUT=1 时启用：
      监控 runtime_acceptance_input.txt，读到新行 → 包装为 RecognizedText
      → put 进 TextQueue。之后所有生产路径保持真实：
      TextQueue → route_user_input → 真实 Planner → Scheduler → Confirmation
      → Executor → notes/reminder 落盘 → ReminderTrigger → SentenceQueue/TTS。

    默认不启用时：本类不做任何事，完全不影响真实麦克风路径。
    """
    def __init__(self, input_file="runtime_acceptance_input.txt"):
        self._file = input_file
        self._lock = threading.Lock()
        self._started_counter = 0

    def _read_pending(self):
        """返回尚未注入的文本行列表，并删除已读行（消费即移除）。

        用"文件剩余行"而非内容去重：同一确认词（如"同意"）在验收的
        不同轮次/位置都可能出现，按内容去重会误跳过重复的确认词。
        """
        lines = []
        try:
            with open(self._file, "r", encoding="utf-8-sig") as f:
                raw_lines = f.readlines()
        except FileNotFoundError:
            return []
        except Exception as e:
            logger.warning(f"acceptance injector read failed: {e}")
            return []

        pending = []
        for raw in raw_lines:
            line = raw.strip()
            if line:
                pending.append(line)
        if not pending:
            return []

        # 消费即移除：重写文件，仅保留未消费行（此时全部消费掉）
        try:
            with open(self._file, "w", encoding="utf-8") as f:
                f.write("")
        except Exception as e:
            logger.warning(f"acceptance injector clear failed: {e}")
        return pending

    def start(self, cancel):
        """后台线程：轮询注入文件，有新行则注入 TextQueue。"""
        def _loop():
            logger.info("Acceptance text injector started (JARVIS_ACCEPTANCE_TEXT_INPUT=1)")
            while not cancel.cancelled:
                try:
                    for line in self._read_pending():
                        from utils.payloads import RecognizedText
                        import time as _t
                        rt = RecognizedText(text=line, timestamp=_t.time())
                        try:
                            TextQueue.put_nowait(rt)
                            self._started_counter += 1
                            logger.info(f"[acceptance-inject] → TextQueue: {line!r} "
                                        f"(#{self._started_counter})")
                        except q.Full:
                            logger.warning("TextQueue full, injection dropped")
                except Exception as e:
                    logger.warning(f"acceptance injector loop error: {e}")
                time.sleep(0.5)
        t = threading.Thread(target=_loop, daemon=True)
        t.start()
        return t


def _controller_daemon(controller, cancel):
    """Controller 状态守护线程（EOS 已移交事件驱动，见 Commit 2）。

    自 Commit 2 起，播放结束（EOS）不再由本守护线程通过
    PCMQueue.empty() 下降沿推导——PCMQueue 瞬时变空（流式 TTS
    合成慢于播放）会误判。EOS 由 TTS worker 在合成完成时广播
    RuntimeEvent.TTS_DONE，controller 的 on_control_event 消费并调用
    on_tts_eos()。本线程仅保留轮询骨架（心跳/遥测预留）。
    """
    while not cancel.cancelled:
        time.sleep(0.05)


def _print_fixed_audio_devices():
    """VOICE_BASELINE：启动时打印并固定音频设备（防默认设备漂移）。"""
    import sounddevice as sd
    from config import SAMPLE_RATE, PCM_SR, BLOCK_SIZE
    try:
        in_idx = INPUT_DEVICE_INDEX
        if in_idx is None:
            in_idx = sd.default.device[0]
        in_dev = sd.query_devices(in_idx)
        logger.info(f"[FIXED DEVICE] input  index={in_idx} name={in_dev['name']!r} "
                    f"native_sr={in_dev['default_samplerate']:.0f} "
                    f"req_sr={SAMPLE_RATE} channels=1 blocksize={BLOCK_SIZE}")
        try:
            out_idx = sd.default.device[1]
            out_dev = sd.query_devices(out_idx)
            logger.info(f"[FIXED DEVICE] output index={out_idx} name={out_dev['name']!r} "
                        f"native_sr={out_dev['default_samplerate']:.0f} "
                        f"used_sr={PCM_SR}")
        except Exception as _oe:
            logger.warn(f"[FIXED DEVICE] output query failed: {_oe}")
    except Exception as _e:
        logger.warn(f"[FIXED DEVICE] failed to enumerate devices: {_e}")


def main():
    logger.info("=" * 40)
    logger.info("Jarvis Runtime + 声纹验证 (M16 Scheduler)")
    logger.info("RFC-001 Patch 1: ControlDispatcher")
    logger.info("=" * 40)
    logger.info("")

    # 仅验收用、默认关闭：JARVIS_ACCEPTANCE_TEXT_INPUT=1 时启用文本注入口,
    # 跳过真实采集/声纹/ASR（注入替代 Agent 入口之前的输入源），其余生产路径全真实。
    import os as _os
    ACCEPTANCE = _os.environ.get("JARVIS_ACCEPTANCE_TEXT_INPUT") == "1"
    if ACCEPTANCE:
        logger.info("[acceptance] JARVIS_ACCEPTANCE_TEXT_INPUT=1 — 文本注入验收模式，跳过采集/声纹/ASR")

    # ── VOICE_BASELINE：恢复最基本语音对话的最小运行模式 ──
    # JARVIS_VOICE_BASELINE=1 时：
    #   1. SV 旁路（VAD 段原样进 ASR，不验证声纹）
    #   2. SPEAKING 期间禁用 barge-in（无 AEC，TTS 回声会误触发打断）
    #   3. 等 PLAYBACK_DONE（扬声器播完）才恢复聆听，而非 TTS_DONE（合成完）
    #   4. 打印并固定音频设备，防默认设备漂移
    #   5. 最小链路日志（segment id/hash 校验）
    BASELINE = _os.environ.get("JARVIS_VOICE_BASELINE") == "1"
    if BASELINE:
        logger.info("=" * 40)
        logger.info("VOICE BASELINE MODE  —  SV 旁路 + 禁打断 + 等播完")
        logger.info("=" * 40)

    cancel = CancellationToken()
    ring = RingBuffer()

    # ── 创建 Dispatcher + Controller ──
    from runtime.control_dispatcher import ControlDispatcher
    ctrl_dispatcher = ControlDispatcher()

    from utils.metrics import MetricsCollector
    metrics = MetricsCollector()
    metrics.start()

    from controller import ConversationController
    # 新版 ConversationController（ReplyStream + PLAYBACK_DONE EOS 屏障）只接受
    # dispatcher；voice_baseline 已内化为“等 PLAYBACK_DONE 才回 IDLE”的通用契约，
    # 不再是 controller 的分支开关。BASELINE 继续用于脚本侧（SV 旁路/禁打断/player dispatcher）。
    controller = ConversationController(dispatcher=ctrl_dispatcher)

    # ── AEC 真回音消除接线（GPT 2026-08-05）：
    #    默认 JARVIS_AEC_ENABLED=0 → 旧 mute 基线完全不变。
    #    开启后创建共享 PlaybackBuffer（Player 喂 TTS 参考 + Capture 拉 ref）
    #    并注入 WebRTCBackend（真 AEC）。JARVIS_AEC_OPEN_MIC=1 时播放期不静音、
    #    VAD 直接看 AEC 处理后的 mic（为 barge-in 铺路）。 ──
    aec_enabled = _os.environ.get("JARVIS_AEC_ENABLED", "0") == "1"
    aec_open_mic = _os.environ.get("JARVIS_AEC_OPEN_MIC", "0") == "1"
    # Barge-in（打断）独立开关（GPT 2026-08-05）：默认关，fail-closed，
    # 不隐式用 aec_open_mic 开启。
    barge_in_enabled = _os.environ.get("JARVIS_BARGE_IN_ENABLED", "0") == "1"

    playback_buffer = None
    echo_backend = None
    if aec_enabled:
        playback_buffer = PlaybackBuffer(
            frame_samples=480,
            max_reference_seconds=30.0,
        )
        try:
            echo_backend = WebRTCBackend()
        except Exception:
            logger.exception(
                "AEC_INIT_FAILED|WebRTCBackend initialization failed")
            # 失败时保持旧 mute 基线，不允许在 Identity 模式下开放麦克风
            if aec_open_mic:
                raise RuntimeError(
                    "AEC open-mic requested, but WebRTCBackend "
                    "could not initialize")
            playback_buffer = None
            echo_backend = None

    if aec_open_mic and not aec_enabled:
        raise RuntimeError(
            "JARVIS_AEC_OPEN_MIC=1 requires JARVIS_AEC_ENABLED=1")

    # barge-in fail-closed（GPT 2026-08-05）：要求真 WebRTC AEC + open-mic 全就绪
    aec_ready = (
        aec_enabled and aec_open_mic
        and playback_buffer is not None
        and echo_backend is not None
        and type(echo_backend).__name__ == "WebRTCBackend"
    )
    if barge_in_enabled and not aec_ready:
        raise RuntimeError(
            "JARVIS_BARGE_IN_ENABLED=1 requires active "
            "WebRTCBackend + PlaybackBuffer + AEC open-mic")

    logger.info(
        "AEC_RUNTIME_WIRING|"
        f"enabled={aec_enabled}|"
        f"open_mic={aec_open_mic}|"
        f"backend="
        f"{type(echo_backend).__name__ if echo_backend else 'Identity/default'}|"
        f"playback_buffer="
        f"{type(playback_buffer).__name__ if playback_buffer else 'None'}"
    )
    logger.info(
        "BARGE_IN_WIRING|"
        f"requested={barge_in_enabled}|"
        f"aec_ready={aec_ready}|"
        f"voice_baseline={BASELINE}|"
        f"effective={barge_in_enabled and aec_ready}"
    )

    # ── Player（baseline 注入 dispatcher 以广播 PLAYBACK_DONE）──
    # ⚠️ controller 必须注册为 dispatcher listener，否则收不到 TTS_DONE/
    #    PLAYBACK_DONE，状态永远卡在 processing（好言的播完不回 idle）——
    #    这是 run_fake_asr_verify/_rc1_longrun 都有、唯独 run_with_speaker 漏了的一行。
    ctrl_dispatcher.register(controller)
    logger.info("Controller registered as ControlListener")

    player = PCMPlayer(cancel_token=cancel, dispatcher=ctrl_dispatcher,
                        playback_buffer=playback_buffer)
    player.start()
    ctrl_dispatcher.register(player)
    logger.info("Player registered as ControlListener")

    # ── Capture（acceptance 模式跳过：注入替代采集）──
    capture = None
    if not ACCEPTANCE:
        if BASELINE:
            _print_fixed_audio_devices()
        capture = Capture(ring, metrics=metrics, controller=controller,
                          device_name=INPUT_DEVICE_NAME, device_index=INPUT_DEVICE_INDEX,
                          voice_baseline=BASELINE,
                          echo_backend=echo_backend, playback_buffer=playback_buffer,
                          barge_in_enabled=barge_in_enabled)
        capture.start(device=INPUT_DEVICE_INDEX)
        ctrl_dispatcher.register(capture)
        logger.info("Capture registered as ControlListener")

    # ── ASR ──
    # 声纹验证旁路路径：默认 AudioQueue = VerifiedAudioQueue（SV 验证后给 ASR）
    # VOICE_BASELINE：不启动 SV、不 patch 队列，ASR 直接消费原始 AudioQueue（VAD 段原样进 ASR）
    sv_worker = None
    asr = None
    if not ACCEPTANCE:
        from utils.queues import AudioQueue as _RawAudioQueue
        if not BASELINE:
            from asr.speaker_verify import SpeakerVerifyWorker
            from utils.queues import VerifiedAudioQueue
            # 替换 AudioQueue 的导入，使 ASRWorker 自然消费 VerifiedAudioQueue
            import utils.queues
            utils.queues.AudioQueue = VerifiedAudioQueue
            # 清空缓存，确保 ASRWorker 用新的 AudioQueue
            if 'asr.worker' in sys.modules:
                del sys.modules['asr.worker']
        from asr.worker import ASRWorker

        if not BASELINE:
            # 启动声纹验证 Worker
            sv_worker = SpeakerVerifyWorker(
                cancel_token=cancel,
                controller=controller,
            )
            sv_worker.start()
            logger.info("SpeakerVerifyWorker started")

        asr = ASRWorker(cancel_token=cancel)
        asr.start()


    # ── Scheduler / Personal Agent（Milestone G: Runtime Entry Integration）──
    # 薄层：route_user_input（确认/取消路由）+ poll + Reminder heartbeat。
    from brain.agent_facade import PersonalAgentRuntime
    from brain.scheduler import BrainDispatcher
    from config import SYSTEM_PROMPT  # 含 Commit 3 回复风格（承接对话/不重复欢迎/1-3句等）
    agent = PersonalAgentRuntime(system_prompt=SYSTEM_PROMPT)
    ctrl_dispatcher.register(agent)
    logger.info("PersonalAgentRuntime registered for reminder playback ACK")
    # 进程级稳定会话 ID（GPT 刀2-C2）：由 PersonalAgentRuntime.__init__ 创建，
    # Memory 用此键；整轮语音对话复用，重启生成新的 → 冷启动不继承旧历史。
    PROC_CONVERSATION_ID = agent.session_id
    barge_recovery = BargeRecoveryGuard(timeout_seconds=4.0)
    logger.info(f"[MEM] process session_id={PROC_CONVERSATION_ID[:20]}... (进程内稳定，重启更新)")
    dispatcher = agent.dispatcher        # BrainDispatcher（兼容现有 poll/has_voice）

    # ── TTS ──
    from tts.worker import TTSWorker
    tts = TTSWorker(cancel_token=cancel, controller=controller, dispatcher=ctrl_dispatcher)
    tts.start()
    ctrl_dispatcher.register(tts)
    logger.info("TTSWorker registered as ControlListener")

    # ── 验收文本注入口（仅 ACCEPTANCE 模式启动）──
    injector = None
    if ACCEPTANCE:
        injector = _AcceptanceTextInjector()
        injector.start(cancel)

    # ── Controller 守护线程 ──
    driver = threading.Thread(
        target=_controller_daemon,
        args=(controller, cancel),
        daemon=True,
    )
    driver.start()
    controller.start_conversation()

    logger.info("")
    logger.info("所有 Worker 已启动 — 声纹验证 + Agent Scheduler + RFC-001 Dispatcher")
    logger.info("（Ctrl+C 退出）")
    logger.info("")

    # ── 主循环 ──
    total_turns = 0
    poll_count = 0
    prev_state = ""
    stuck_count = 0
    # Text observed while SPEAKING is owned locally until LISTENING.  Keep a
    # deque rather than one slot: a non-barge ASR result (for example call
    # audio) must not head-of-line block a later verified stop command.
    # Never round-trip items through TextQueue: ASR may refill it first.
    pending_texts = deque()
    try:
        while not cancel.cancelled:
            controller_state = controller.state.value
            if controller_state != prev_state:
                logger.info(f"[STATE] {prev_state} → {controller_state} "
                            f"(sqsz={SentenceQueue.qsize()}, has_voice={dispatcher.has_voice()})")
                prev_state = controller_state
                stuck_count = 0

            # 防卡死（兜底，不该触发）。只对 processing(AI 推理) 兜底——
            # speaking 是正在播报 TTS 音频，属健康状态：长播报(如背出师表 30s+)
            # 会持续 speaking 数十秒，若把 speaking 也判卡死会误杀、强制回监听
            # 导致播报被状态重置打断（作者实测"长故事播到一半断"的真根因）。
            if controller_state == "processing":
                stuck_count += 1
                if stuck_count >= 600:  # 30秒推理无进展才兜底
                    logger.warn(f"SAFETY: processing stuck {stuck_count} rounds → force LISTENING")
                    controller.start_conversation()
                    stuck_count = 0
            elif (
                controller_state == "speaking"
                and not TextQueue.empty()
            ):
                # Compatibility path: normally owner SV has already performed
                # the physical interrupt before remote ASR starts.  If a custom
                # SV provider did not do so, final non-empty ASR still promotes
                # the interruption here.
                pending_text = _take_text_while_speaking(
                    controller, TextQueue)
                if pending_text is not None:
                    if pending_text.barge_candidate:
                        # Route the command that caused the physical interrupt
                        # before older ordinary text buffered during playback.
                        pending_texts.appendleft(pending_text)
                        logger.info(
                            "BARGE_VERIFIED_TEXT|"
                            f"text={pending_text.text!r}|"
                            f"conv={pending_text.conversation_id}"
                        )
                    else:
                        pending_texts.append(pending_text)
                time.sleep(0.05)
            else:
                stuck_count = 0

            # 1. Reminder heartbeat + 轮询 Scheduler（含到期通知）
            try:
                agent.tick_reminders()
            except Exception as _e:
                logger.warning(f"tick_reminders failed: {_e}")
            sentences = list(agent.poll())
            # 主动提醒不得与普通回复/SPEAKING 交错。先原子取得 Controller 的
            # LISTENING→PROCESSING，再消费一批提醒；否则提醒保持 queued 待下轮。
            if not sentences and _notification_gate_ready(agent, controller, player):
                notification_id = agent.next_notification_id()
                if notification_id and controller.begin_proactive_output(notification_id):
                    sentences = list(agent.poll_notifications(notification_id))
            poll_count += 1
            if sentences:
                logger.info(f"poll #{poll_count} got {len(sentences)} sentences: "
                            f"{[s.text[:30] for s in sentences]}")
            for s in sentences:
                logger.info(
                    "TTS_ENQUEUE|"
                    f"conv={s.conversation_id}|"
                    f"sent={s.sentence_id}|"
                    f"last={s.is_last}|"
                    f"chars={len(s.text)}|"
                    f"interruptible={s.interruptible}|"
                    f"q={SentenceQueue.qsize()}|"
                    f"ts={time.monotonic():.6f}"
                )
                try:
                    SentenceQueue.put_nowait(s)
                    logger.info(f"→ SentenceQueue: \"{s.text[:30]}\" "
                                f"(conv={s.conversation_id[:8] if s.conversation_id else '?'})")
                except q.Full:
                    logger.error(
                        "TTS_DROP|"
                        "reason=sentence_queue_full|"
                        f"conv={s.conversation_id}|"
                        f"sent={s.sentence_id}|"
                        f"last={s.is_last}|"
                        f"q={SentenceQueue.qsize()}"
                    )

            checkpoint_id = tts.resume_checkpoint_id
            barge_recovery.observe(checkpoint_id)

            # 2. 从 TextQueue 获取新输入
            controller_state = controller.state.value
            if controller_state == "listening":
                tq_size = TextQueue.qsize()
                if tq_size > 0:
                    logger.info(f"TQ peek: {tq_size} items waiting, state={controller_state}")
                try:
                    if pending_texts:
                        text = pending_texts.popleft()
                    else:
                        text = TextQueue.get(timeout=0.1)
                    barge_recovery.confirm_user_text()
                    total_turns += 1
                    if BASELINE:
                        logger.info(f"[ASR_TEXT] \"{text.text[:60]}\" "
                                    f"conv={text.conversation_id[:8] if text.conversation_id else '?'}")
                        logger.info(f"[BRAIN_SUBMIT] turn #{total_turns}")
                    logger.info(f"▶ brain turn #{total_turns}: \"{text.text}\"")
                    logger.info(f"   (dispatcher.has_voice={dispatcher.has_voice()}, "
                                f"controller_state={controller_state})")
                    # PLAYBACK_DONE/TTS_FAILED 都必须把 Controller 恢复到
                    # LISTENING；只有 LISTENING 才能开始下一轮 PROCESSING。
                    controller.on_vad_timeout()
                    # Milestone G: route_user_input（确认/取消路由 vs 新任务）
                    # 会话 ID：优先用 ASR 携带的（后续接入 Voice UI 流式会话时用），
                    # 为空则兜底用进程级稳定 ID（当前语音场景）。
                    conv_id = text.conversation_id or PROC_CONVERSATION_ID
                    intent = _barge_followup_intent(text.text)
                    if tts.has_resume and intent == "resume":
                        resumed = tts.take_resume_sentences(conv_id)
                        logger.info(
                            "BARGE_RESUME_ROUTE|"
                            f"conv={conv_id}|sentences={len(resumed)}"
                        )
                        for sentence in resumed:
                            SentenceQueue.put_nowait(sentence)
                    elif intent == "previous" and tts.has_previous_resume:
                        resumed = tts.take_previous_resume_sentences(conv_id)
                        logger.info(
                            "BARGE_PREVIOUS_ROUTE|"
                            f"conv={conv_id}|sentences={len(resumed)}"
                        )
                        for sentence in resumed:
                            SentenceQueue.put_nowait(sentence)
                    elif tts.has_resume and intent == "stop":
                        # Stop means pause: physical playback is already
                        # interrupted, but retain the remainder so a later
                        # "continue" can resume. A real new task will replace
                        # and discard it in the branch below.
                        controller.start_conversation()
                        logger.info(f"BARGE_PAUSE_ROUTE|conv={conv_id}")
                    else:
                        # A pure wake word may precede "continue"; preserve the
                        # snapshot. For replacement, submit first and only
                        # transition the checkpoint after the Agent accepts a
                        # real new task. Submission failure therefore leaves
                        # the interrupted task recoverable.
                        routed = agent.route_user_input(text.text, conv_id)
                        if (
                            tts.has_resume
                            and intent in {"replace", "previous"}
                            and routed != "confirm"
                        ):
                            tts.supersede_resume(routed)
                            logger.info(
                                "BARGE_REPLACE_ROUTE|"
                                f"conv={conv_id}|replacement_task={routed}"
                            )
                except q.Empty:
                    if barge_recovery.should_resume(
                        checkpoint_id=tts.resume_checkpoint_id,
                        listening=True,
                        voice_active=bool(capture and capture.speech_active),
                        asr_busy=bool(asr and asr.processing),
                        audio_pending=not AudioQueue.empty(),
                        text_pending=not TextQueue.empty(),
                    ):
                        resumed = tts.take_resume_sentences(PROC_CONVERSATION_ID)
                        if resumed:
                            controller.on_vad_timeout()
                            for sentence in resumed:
                                SentenceQueue.put_nowait(sentence)
                            logger.info(
                                "BARGE_AUTO_RESUME|reason=no_asr_text|"
                                f"checkpoint={checkpoint_id}|sentences={len(resumed)}"
                            )
            else:
                tq_size = TextQueue.qsize()
                if tq_size > 0:
                    logger.info(f"TQ blocked: {tq_size} items, state={controller_state}")
                time.sleep(0.05)

    except KeyboardInterrupt:
        logger.info("\n⛔ 关闭中...")

    # ── 有序关闭 ──
    logger.info("shutting down...")
    controller.shutdown()
    if capture is not None:
        capture.stop()
    if asr is not None:
        asr.stop()
    tts.stop()
    player.stop()
    metrics.stop()
    logger.info("done")


if __name__ == "__main__":
    main()
