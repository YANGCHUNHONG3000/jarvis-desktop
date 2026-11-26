"""Continuous companion composition over the frozen audio/controller components.

One admitted utterance uses one ASR/model call and sequential TTS transport parts. Interrupting
output never closes an already admitted paid stream: it is drained and accounted
for, while its remaining PCM is discarded. No microphone is opened by prepare().
"""
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
import os
from pathlib import Path
import queue
import threading
import time
import uuid

from controller import ConversationController
from runtime.control_dispatcher import ControlDispatcher
from runtime.invariants import InvariantEngine
from runtime.telemetry import TelemetryCollector
from utils.payloads import PCMChunk, RuntimeEvent
from .voice_cloud import DoubaoVoice, VoiceDeepSeekClient, VoiceCloudError
from .voice_companion import SYSTEM, MEMORY_DISABLED, MEMORY_GUIDE, device_info
from .voice_owner import load_owner_profile
from .voice_interaction import read_interaction
from .voice_reply_audio import ReplyAudioSpool, tts_transport_parts


class TurnInterrupted(Exception):
    pass


class CurrentControllerEvents:
    """A delayed old playback event must not transition a newer conversation."""
    def __init__(self, controller):
        self.controller = controller

    def on_control_event(self, event, payload=None):
        if (payload or {}).get('conversation_id') == self.controller.conversation_id:
            self.controller.on_control_event(event, payload)


def guarded_player_type():
    from audio.player import PCMPlayer

    class GuardedPCMPlayer(PCMPlayer):
        """Serialize stale in-flight dequeue/flush at the composition boundary."""
        guard = None

        def __init__(self, **kwargs):
            self.output_latency=kwargs.pop('output_latency','low')
            super().__init__(**kwargs)
            self.boundary_lock = threading.RLock()
            self.completion = threading.local()
            target = self._dispatcher
            owner = self

            class PlaybackEvents:
                def broadcast(self, event, payload):
                    if event == RuntimeEvent.PLAYBACK_DONE:
                        owner.completion.conversation_id = payload['conversation_id']
                    target.broadcast(event, payload)
            self._dispatcher = PlaybackEvents()

        def start(self):
            # The dedicated voice process has one output stream. Use PortAudio's
            # supported low-latency setting only while the frozen player opens
            # it; restore library defaults before capture or any later playback.
            import sounddevice as sd
            previous=sd.default.latency[1]
            try:
                sd.default.latency[1]=self.output_latency
                super().start()
            finally:sd.default.latency[1]=previous

        def _ingest_pcm_chunk(self, chunk):
            with self.guard.lock:
                job = self.guard.active
                if (job is None or job.interrupted.is_set() or job.output_stop.is_set() or self.guard.stop_event.is_set()
                        or chunk.conversation_id != job.row['id']):
                    return
                super()._ingest_pcm_chunk(chunk)

        def on_control_event(self, event, payload=None):
            with self.guard.lock if self.guard is not None else self.boundary_lock:
                super().on_control_event(event, payload)

        def _reset_playback_batch_state(self, *, reason):
            # The frozen monitor dispatches DONE then resets. An interrupt may
            # admit a newer batch during that gap; never reset the newer batch.
            with self.guard.lock if self.guard is not None else self.boundary_lock:
                expected = getattr(self.completion, 'conversation_id', None)
                if reason == 'playback_done' and expected != self._active_conversation_id:
                    return
                super()._reset_playback_batch_state(reason=reason)

    return GuardedPCMPlayer


def bounded_history(history, user):
    """Retain complete context; the provider's context contract is checked before payment."""
    return deepcopy(history)


class AudioRuntime:
    """Hardware wiring only; the existing controller owns all runtime state."""
    def __init__(self, device):
        self.mode, self.mode_info = read_interaction()
        import numpy as np
        from audio.capture import Capture
        from audio.echo.webrtc import WebRTCBackend
        from audio.playback_buffer import PlaybackBuffer
        from audio.ringbuffer import RingBuffer
        from utils.payloads import CancellationToken
        from utils.queues import AudioQueue, VerifiedAudioQueue, PCMQueue, RawAudioQueue

        self.device = device
        self.dispatcher = ControlDispatcher()
        self.controller = ConversationController(dispatcher=self.dispatcher)
        self.dispatcher.register(CurrentControllerEvents(self.controller))
        self.input_queue, self.pcm_queue = VerifiedAudioQueue, PCMQueue
        for fifo in (AudioQueue, VerifiedAudioQueue, PCMQueue, RawAudioQueue):
            if not fifo.empty():
                raise VoiceCloudError('voice_runtime_queue_not_empty')
        self.cancel = CancellationToken()
        from .voice_turn_end import TurnEndGate
        self.turn_end_gate=TurnEndGate()
        self.backend = WebRTCBackend()
        self.backend.process(np.zeros(480, dtype=np.int16), np.zeros(480, dtype=np.float32))
        if self.backend._degraded or self.backend._proc_aec is None:
            raise VoiceCloudError('voice_realtime_aec_unavailable')
        # This is the dedicated voice process, never a system network change.
        os.environ['JARVIS_AEC_OPEN_MIC'] = '1'
        os.environ['HF_HUB_OFFLINE'] = '1'
        os.environ['MODELSCOPE_OFFLINE'] = '1'
        os.environ['TRANSFORMERS_OFFLINE'] = '1'
        snapshots = Path.home()/'.cache/modelscope/models/iic--speech_campplus_sv_zh-cn_16k-common/snapshots'
        if self.mode == 'owner' and (not snapshots.is_dir() or not any(p.is_dir() for p in snapshots.iterdir())):
            raise VoiceCloudError('voice_realtime_owner_model_not_cached')
        self.reference = PlaybackBuffer()
        self.capture = Capture(RingBuffer(), controller=self.controller,
            device_name=device['input_name'], device_index=device['input_id'],
            echo_backend=self.backend, playback_buffer=self.reference, barge_in_enabled=True,
            turn_end_gate=self.turn_end_gate)
        self.capture.MAX_SPEECH_MS = 25000
        if not self.capture._barge_in_ready:
            raise VoiceCloudError('voice_realtime_barge_unavailable')
        self.player = guarded_player_type()(cancel_token=self.cancel, dispatcher=self.dispatcher,
            device_index=device['output_id'], playback_buffer=self.reference)
        self.speech_interrupt_gate = None
        if self.mode == 'owner':
            from asr.speaker_verify import SpeakerVerifyWorker
            self.owner_path, self.owner_info = load_owner_profile()
            self.admission = SpeakerVerifyWorker(voiceprint_path=str(self.owner_path),
                cancel_token=self.cancel, controller=self.controller)
            embedding = self.admission._load_voiceprint(self.admission._voiceprint_path)
            if (embedding is None or embedding.shape != (192,) or not np.isfinite(embedding).all()
                    or float(np.linalg.norm(embedding)) == 0):
                raise VoiceCloudError('voice_realtime_owner_voiceprint_unavailable')
            if self.admission.threshold < .30 or self.admission._barge_threshold < .34:
                raise VoiceCloudError('voice_realtime_owner_threshold_lowered')
        else:
            from .voice_headphones import SpeechInterruptGate, HeadphoneSpeechWorker
            self.owner_info = {'kind': 'disabled_for_selected_headphones', 'identity_verification': False}
            self.capture.PRE_ROLL_MS = 360
            self.speech_interrupt_gate = SpeechInterruptGate(
                self.capture._barge_speech_gate, self.capture, self.controller)
            self.capture._barge_speech_gate = self.speech_interrupt_gate
            self.admission = HeadphoneSpeechWorker(cancel_token=self.cancel, controller=self.controller,
                                                  interrupt_gate=self.speech_interrupt_gate)
        self.started = False

    def prepare(self):
        # Empty queues only: load the cached model, no microphone or API.
        self.admission.start()
        if self.mode == 'owner' and (self.admission._model is None or self.admission._voiceprint_embedding is None):
            raise VoiceCloudError('voice_realtime_owner_not_ready')
        if read_interaction()[1] != self.mode_info:
            raise VoiceCloudError('voice_realtime_interaction_changed')
        if self.mode == 'owner' and load_owner_profile()[1] != self.owner_info:
            raise VoiceCloudError('voice_realtime_owner_changed')
        self.turn_end_gate.prepare()

    def attach(self, listener):
        # Controller completes transitions before the session observes an event.
        # Session invalidates production before Player flushes interrupted PCM.
        self.player.guard = listener
        self.dispatcher.register(listener)
        self.dispatcher.register(self.player)
        self.dispatcher.register(self.capture)

    def start(self, session_id):
        if device_info() != self.device:
            raise VoiceCloudError('voice_realtime_device_changed')
        if read_interaction()[1] != self.mode_info:
            raise VoiceCloudError('voice_realtime_interaction_changed')
        if self.mode == 'owner' and load_owner_profile()[1] != self.owner_info:
            raise VoiceCloudError('voice_realtime_owner_changed')
        self.player.start()
        self.controller.start_conversation(session_id)
        self.capture.set_conversation_id(session_id)
        self.capture.start(device=self.device['input_id'])
        self.started = True

    def health(self):
        if self.turn_end_gate.error or not self.turn_end_gate.running:
            raise VoiceCloudError('voice_realtime_turn_detector_failed')
        if (self.backend._degraded or not self.admission.running
                or self.dispatcher.summary()['error_count']):
            raise VoiceCloudError('voice_realtime_audio_guard_failed')
        if self.started and (not self.capture.running or not self.player.running):
            raise VoiceCloudError('voice_realtime_audio_device_stopped')
        if self.started and (not self.capture._thread.is_alive() or not self.capture._stream.active):
            raise VoiceCloudError('voice_realtime_capture_stopped')
        if self.capture.dropped_frames:
            raise VoiceCloudError('voice_realtime_capture_overflow')

    def stop(self):
        try:
            self.final_reference = self.reference.stats()
            self.capture.stop()
            self.cancel.cancel()
            self.player.stop()
            if self.admission._thread is not None:
                self.admission._thread.join(timeout=2)
            self.backend.destroy()
        finally:self.turn_end_gate.close()

    def diagnostics(self):
        return {'microphone_opened': self.started, 'capture_callbacks': self.capture.callback_count,
            'microphone_active': bool(self.capture._stream is not None and self.capture._stream.active),
            'speaker_active': self.player.running, 'owner_profile': self.owner_info,
            'interaction': self.mode_info,
            'admission': {'total': self.admission.total_segments,
                'accepted': self.admission.verified_segments, 'rejected': self.admission.rejected_segments,
                'error': getattr(self.admission, 'error', None),
                'last_result': getattr(self.admission, 'last_result', None)},
            'speech_interrupts': self.speech_interrupt_gate.snapshot() if self.speech_interrupt_gate else [],
            'capture_dropped_frames': self.capture.dropped_frames,
            'owner_segments': self.admission.total_segments if self.mode == 'owner' else 0,
            'owner_verified': self.admission.verified_segments if self.mode == 'owner' else 0,
            'owner_rejected': self.admission.rejected_segments if self.mode == 'owner' else 0,
            'aec_degraded': self.backend._degraded,
            'reference': self.reference.stats(),
            'reference_before_cleanup': getattr(self, 'final_reference', None),
            'turn_end':self.turn_end_gate.diagnostics(),
            'normal_end_silence_ms': self.turn_end_gate.minimum_silence_ms,
            'barge_end_silence_ms': self.turn_end_gate.minimum_silence_ms,
            'segment_safety_limit_ms': self.capture.MAX_SPEECH_MS}


@dataclass
class VoiceTurn:
    row: dict
    interrupted: threading.Event = field(default_factory=threading.Event)
    producer_done: threading.Event = field(default_factory=threading.Event)
    playback_done: threading.Event = field(default_factory=threading.Event)
    output_stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    pump_thread: threading.Thread | None = None
    spool: ReplyAudioSpool | None = None


class RealtimeConversation:
    def __init__(self, runtime, *, voice=None, model_factory=VoiceDeepSeekClient, notify=lambda: None,
                 memory=None, resume_history=True,expression=None,initiative=None,capabilities=None):
        self.runtime, self.notify = runtime, notify
        # Cancellation is admission to a stage, not cancellation of its receipt.
        self.voice = voice if voice is not None else DoubaoVoice(stop=lambda: False)
        self.model_factory = model_factory
        self.lock = threading.RLock()
        self.stop_event, self.done = threading.Event(), threading.Event()
        self.telemetry = TelemetryCollector()
        self.session_id = uuid.uuid4().hex
        self.history, self.turns, self.pending = [], [], deque()
        self.memory=memory
        self.expression=expression
        self.initiative=initiative
        self.capabilities=capabilities
        self.memory_history_ids=set()
        self.memory_state={'enabled':memory is not None,'restored_turns':0}
        if memory is not None:
            initial=memory.initial
            if resume_history:
                self.history=deepcopy(initial['history'])
                self.memory_history_ids=set(initial['turn_ids'])
            self.memory_state.update({k:v for k,v in initial.items() if k not in ('history','turn_ids')})
            self.memory_state['restored_turns']=len(self.memory_history_ids)
        self.active = None
        self.thread = None
        self.error = None
        self.status = 'ready'
        runtime.attach(self)

    def new_topic(self):
        with self.lock:
            if self.thread is not None:raise VoiceCloudError('voice_memory_topic_already_started')
            self.history=[];self.memory_history_ids=set()
            self.memory_state.update(restored_turns=0,new_topic=True)

    def update(self, job, **values):
        with self.lock:
            job.row.update(values)
        self.notify()

    def on_control_event(self, event, payload=None):
        payload = payload or {}
        with self.lock:
            job = self.active
            if job is None or payload.get('conversation_id') != job.row['id']:
                return
            if event == RuntimeEvent.INTERRUPT:
                job.interrupted.set()
                job.row.setdefault('control_interrupts', []).append(
                    {'reason': payload.get('reason'), 'monotonic': time.monotonic()})
                job.row.update(interrupted=True, interrupt_reason=payload.get('reason', 'barge_in'),
                    interrupt_monotonic=time.monotonic())
            elif event == RuntimeEvent.PLAYBACK_DONE:
                job.row.update(playback_done_monotonic=time.monotonic(), played=True)
                job.playback_done.set()
            elif event in (RuntimeEvent.TTS_STARTED, RuntimeEvent.TTS_DONE, RuntimeEvent.TTS_FAILED):
                self.telemetry.record('tts', event.value.removeprefix('tts_'), conversation_id=job.row['id'])

    def emit(self, job, event, **values):
        self.runtime.dispatcher.broadcast(event, {'conversation_id': job.row['id'], **values})

    def interrupt(self, reason):
        with self.lock:
            job = self.active
            if job is None:
                return
            job.interrupted.set()
            job.row.update(interrupted=True, interrupt_reason=reason,
                           interrupt_monotonic=time.monotonic())
            if self.runtime.controller.state.value == 'speaking':
                self.runtime.controller.on_vad_trigger()
            else:
                self.emit(job, RuntimeEvent.FLUSH_PCM, reason=reason)
                # A superseded ASR/model stage has no TTS lifecycle to fail.
                self.runtime.controller.on_tts_failed({'reason': reason})

    def request_stop(self, reason='user_stop'):
        with self.lock:
            self.stop_event.set()
            self.interrupt(reason)
            if self.error is None:
                self.status = 'stopping'
        self.notify()

    def admit(self, job, stage):
        # Atomic with request_stop/interrupt. Only this already admitted stage
        # may finish after stop; every subsequent stage must re-enter this gate.
        with self.lock:
            if self.stop_event.is_set() or job.interrupted.is_set():
                raise TurnInterrupted()
            if (job.row.get('origin')=='initiative' and self.initiative is not None
                    and not self.initiative.current(job.initiative['revision'])):
                self.interrupt('initiative_superseded')
                raise TurnInterrupted()
            job.row['stage'] = stage
            job.row.setdefault('admissions', []).append({'stage': stage, 'monotonic': time.monotonic()})
        self.notify()

    def publish(self, job, data, index, *, terminal=False):
        while not self.output_stopped(job):
            with self.lock:
                if self.output_stopped(job):
                    return False
                fifo = self.runtime.pcm_queue
                with fifo.mutex:
                    queued = sum(len(chunk.data) for chunk in fifo.queue)
                buffered = queued+getattr(self.runtime.player, '_cache_size', lambda: 0)()
                # A working-memory / latency window, never a total-audio cap.
                if buffered < 24000*2*3 or terminal:
                    try:
                        fifo.put_nowait(PCMChunk(data, job.row['id'], 0, index, terminal))
                    except queue.Full:
                        job.row['output_error'] = 'voice_realtime_pcm_queue_full'
                        self.interrupt('output_overflow')
                        return False
                    return True
            time.sleep(.01)
        return False

    def output_stopped(self, job):
        return self.stop_event.is_set() or job.interrupted.is_set() or job.output_stop.is_set()

    def stop_output(self, job, reason):
        with self.lock:
            job.output_stop.set()
            self.emit(job, RuntimeEvent.FLUSH_PCM, reason=reason)
            self.runtime.controller.on_tts_failed({'reason': reason})

    def pump_audio(self, job):
        queued, index = 0, 0
        try:
            for index, data in enumerate(job.spool.packets(lambda: self.output_stopped(job))):
                if not self.publish(job, data, index):
                    return
                queued += len(data)
            if job.spool.success and not self.output_stopped(job):
                self.publish(job, b'', index+1, terminal=True)
        except Exception:
            self.update(job, output_error='voice_audio_playback_pump_failed')
            self.stop_output(job, 'playback_pump_failed')
        finally:
            self.update(job, queued_pcm_bytes=queued,
                output_discarded=self.output_stopped(job), audio_buffer='temporary_file')

    def wait_tts_prefetch(self, job):
        player = self.runtime.player
        if not hasattr(player, '_bytes_rendered'):
            return not self.output_stopped(job)
        while not self.output_stopped(job):
            rendered = max(0, player._bytes_rendered-job.row['rendered_start_bytes'])
            if job.spool.size-rendered <= 24000*2*3:
                return True
            time.sleep(.02)
        return False

    def produce(self, job, segment, history):
        voice, model = self.voice, None
        voice.last_asr = voice.last_tts = None
        tts_started, tts_admitted, total = False, False, 0
        tts_calls, synthesized = [], 0
        tts_phase=None
        streamed=[];stream_pending='';stream_active=False
        def synthesize_parts(parts):
            nonlocal tts_started,tts_admitted,total,synthesized,tts_phase
            for part in parts:
                if tts_calls:
                    if not self.wait_tts_prefetch(job):return
                    if self.output_stopped(job):return
                self.admit(job,'synthesizing');tts_admitted=True
                if tts_phase is None:
                    tts_phase=time.monotonic();job.spool=ReplyAudioSpool()
                    self.update(job,rendered_start_bytes=getattr(self.runtime.player,'_bytes_rendered',0))
                if not part.strip():synthesized+=len(part);continue
                voice.last_tts=None
                try:
                    chunks=(voice.synthesize(part,voice_control=self.expression.tts_control(job.row['voice_control']))
                        if self.expression is not None else voice.synthesize(part))
                    for data in chunks:
                        if not data:continue
                        if not tts_started:
                            tts_started=True
                            with self.lock:self.emit(job,RuntimeEvent.TTS_STARTED)
                            self.update(job,first_pcm_monotonic=time.monotonic(),
                                first_pcm_from_segment_end_seconds=round(time.monotonic()-job.row['segment_end_monotonic'],3),
                                first_pcm_from_tts_seconds=round(time.monotonic()-tts_phase,3))
                            job.pump_thread=threading.Thread(target=self.pump_audio,args=(job,),name='ReplyAudioPlaybackPump',daemon=True)
                            job.pump_thread.start()
                        total+=len(data)
                        if not self.output_stopped(job):
                            try:job.spool.append(data)
                            except OSError:
                                self.update(job,output_error='voice_audio_buffer_failed');self.stop_output(job,'audio_buffer_failed')
                    synthesized+=len(part)
                finally:
                    if voice.last_tts is not None:tts_calls.append(deepcopy(voice.last_tts))
        try:
            phase=time.monotonic()
            if job.row.get('origin')=='initiative':
                prepared=job.initiative['decision']
                reply=prepared['speech']
                self.update(job,input='',voice_control=dict(style=prepared['style'],speech_rate=prepared['speech_rate'],status='valid'))
                if self.memory is not None:
                    self.memory.request('begin_proactive',turn_id=job.row['id'],session_id=self.session_id,
                        reason=prepared['reason'],event_id=job.initiative['id'])
                    self.update(job,memory_input_saved=True)
            else:
                from .voice_capabilities import ManualQuestion
                manual = isinstance(segment, ManualQuestion)
                self.admit(job, 'reading_question' if manual else 'recognizing')
                acoustic_ticket=self.expression.begin(segment.pcm) if self.expression is not None and not manual else None
                phase = time.monotonic()
                cloud_cue=self.expression is not None and not manual and getattr(self.expression,'asr_emotion',False)
                text = (segment.text if manual else voice.transcribe(segment.pcm,emotion=True,request_id=acoustic_ticket.identifier)
                    if cloud_cue else voice.transcribe(segment.pcm))
                self.update(job, input=text, asr_seconds=round(time.monotonic()-phase, 3))
                if not text or not text.strip():
                    raise VoiceCloudError('voice_recognition_empty')
                if self.memory is not None:
                    self.memory.request('begin',turn_id=job.row['id'],session_id=self.session_id,user_text=text)
                    self.update(job,memory_input_saved=True)
                if text.strip(' 。！!，,？?') in {'停止', '结束聊天', '停止聊天', '结束对话'}:
                    self.request_stop('voice_stop')
                    raise TurnInterrupted()
                memory_context=None
                if self.memory is not None:
                    with self.lock:excluded=list(self.memory_history_ids|{job.row['id']})
                    memory_context=self.memory.request('recall',query=text,exclude_ids=excluded)
                    self.update(job,memory_retrieved_ids=[item['turn_id'] for item in memory_context['retrieved']],
                        memory_recall_ms=memory_context['elapsed_ms'])
                initiative_context=None
                initiative_revision=None
                if self.initiative is not None and self.initiative.context()['enabled']:
                    initiative_revision,quiet=self.initiative.observe_user(text,job.row['id'])
                    if quiet:
                        self.update(job,quiet_requested=True)
                        self.interrupt('user_requested_quiet')
                        raise TurnInterrupted()
                    initiative_context=self.initiative.context()
                self.admit(job, 'thinking')
                # Each new verified human utterance is a separate bounded task.
                model = self.model_factory(should_stop=lambda: False)
                extra = (dict(capabilities=self.capabilities, images_png=segment.images if manual else None,
                    admit_extra=lambda stage:self.admit(job,stage)) if self.capabilities is not None else {})
                workbuddy_policy_receipts = []
                def authorize_workbuddy_policy(policy):
                    self.admit(job, 'authorizing_workbuddy')
                    receipt = self.initiative.apply_feedback(policy, text, job.row['id'],
                        initiative_revision, with_receipt=True)
                    workbuddy_policy_receipts.append(receipt)
                    self.update(job, initiative_feedback_status='parsed_json' if policy is not None else 'missing')
                    if not receipt['accepted']:
                        self.update(job, initiative_feedback_error=receipt['error'])
                        raise VoiceCloudError('voice_initiative_feedback_rejected')
                    if receipt['quiet']:
                        self.interrupt('user_requested_quiet')
                        raise TurnInterrupted()
                    self.admit(job, 'authorizing_workbuddy')
                if getattr(self.capabilities, 'workbuddy', None) is not None:
                    from .voice_workbuddy import WorkBuddyTurn
                    extra['workbuddy_turn'] = WorkBuddyTurn(job.row['id'],
                        lambda: self.stop_event.is_set() or job.interrupted.is_set(),
                        lambda value: self.update(job, workbuddy=deepcopy(value)),
                        authorize_workbuddy_policy if initiative_context is not None else None)
                def on_stream(control,policy,part):
                    nonlocal stream_active,stream_pending
                    if part is None:
                        self.admit(job,'thinking')
                        if initiative_context is not None:
                            receipt=self.initiative.apply_feedback(policy,text,job.row['id'],initiative_revision,with_receipt=True)
                            workbuddy_policy_receipts.append(receipt)
                            self.update(job,initiative_feedback_status='parsed_json' if policy is not None else 'missing')
                            if not receipt['accepted']:
                                self.update(job,initiative_feedback_error=receipt['error'])
                                raise VoiceCloudError('voice_initiative_feedback_rejected')
                            if receipt['quiet']:
                                self.update(job,quiet_requested=True);self.interrupt('user_requested_quiet');raise TurnInterrupted()
                        stream_active=True;self.update(job,voice_control=deepcopy(control),reply_streaming=True)
                        return
                    streamed.append(part);stream_pending+=part
                    if self.output_stopped(job):return
                    if not tts_calls:stream_pending=stream_pending.lstrip()
                    if not tts_calls or len(stream_pending)>=80:
                        available=stream_pending.rstrip();stream_pending=stream_pending[len(available):]
                        if available:
                            self.update(job,reply=''.join(streamed).strip())
                            synthesize_parts(tts_transport_parts(available))
                on_stream.on_error=lambda:self.stop_output(job,'stream_failed') if job.spool is not None else None
                if getattr(model,'supports_reply_stream',False) and self.expression is not None and self.capabilities is not None:
                    extra['on_stream']=on_stream
                phase = time.monotonic()
                if self.expression is not None:
                    if manual:
                        acoustic_context={'available':False,'reason':'manual_question_has_no_audio'}
                    elif cloud_cue:
                        acoustic_context=self.expression.context(acoustic_ticket,text,asr_call=deepcopy(voice.last_asr))
                    else:acoustic_context=self.expression.context(acoustic_ticket,text)
                    self.update(job,acoustic_context=acoustic_context)
                    # A local cue deadline/interrupt cannot admit a new paid stage.
                    self.admit(job,'thinking')
                    guide=MEMORY_GUIDE if self.memory is not None else MEMORY_DISABLED
                    reply=model.reply(SYSTEM+guide+self.expression.system(),bounded_history(history,text),text,
                        memory_context=memory_context,acoustic_context=acoustic_context,voice_persona=self.expression.persona,
                        **extra,
                        **({'initiative_context':initiative_context} if initiative_context is not None else {}))
                    self.update(job,voice_control=deepcopy(model.last_voice_control))
                elif self.memory is None:
                    reply = model.reply(SYSTEM+MEMORY_DISABLED, bounded_history(history, text), text,
                        **extra,
                        **({'initiative_context':initiative_context} if initiative_context is not None else {}))
                else:
                    reply = model.reply(SYSTEM+MEMORY_GUIDE, bounded_history(history, text), text,memory_context=memory_context,
                        **extra,
                        **({'initiative_context':initiative_context} if initiative_context is not None else {}))
                if initiative_context is not None:
                    feedback_receipt=(workbuddy_policy_receipts[0] if workbuddy_policy_receipts else
                        self.initiative.apply_feedback(getattr(model,'last_initiative',None),text,
                        job.row['id'],initiative_revision,with_receipt=True))
                    quiet=feedback_receipt['quiet']
                    self.update(job,initiative_feedback_status=getattr(model,'last_initiative_status','missing'))
                    if not feedback_receipt['accepted']:
                        # Never speak an uncommitted promise from rejected metadata.
                        self.update(job,initiative_feedback_error=feedback_receipt['error'])
                        raise VoiceCloudError('voice_initiative_feedback_rejected')
                    if quiet:
                        self.update(job,quiet_requested=True)
                        self.interrupt('user_requested_quiet')
                        raise TurnInterrupted()
            self.update(job, reply=reply, model_seconds=round(time.monotonic()-phase, 3))
            if self.memory is not None:
                status=self.memory.request('reply',turn_id=job.row['id'],assistant_text=reply,
                    model_receipt=(model.last_call if model is not None else job.initiative['receipt']))
                with self.lock:self.memory_state.update(status)
                self.update(job,memory_reply_saved=True)
            if stream_active:
                if ''.join(streamed).strip()!=reply:raise VoiceCloudError('voice_stream_reply_mismatch')
                if stream_pending.strip() and not self.output_stopped(job):synthesize_parts(tts_transport_parts(stream_pending.rstrip()))
            else:synthesize_parts(tts_transport_parts(reply))
            if not total:
                raise VoiceCloudError('voice_no_pcm')
            self.emit(job, RuntimeEvent.TTS_DONE)
            self.update(job, generated_pcm_bytes=total,
                tts_drain_completed=True, tts_seconds=round(time.monotonic()-(tts_phase or time.monotonic()), 3),
                synthesized_characters=synthesized, tts_text_complete=synthesized == len(reply))
            job.spool.finish(True)
            if job.pump_thread is not None:
                job.pump_thread.join()
            if job.row.get('output_error'):
                raise VoiceCloudError(job.row['output_error'])
            self.update(job, producer_state='completed')
        except TurnInterrupted:
            if tts_started and not job.row.get('tts_drain_completed'):
                self.emit(job,RuntimeEvent.TTS_DONE)
                self.update(job,tts_drain_completed=True,generated_pcm_bytes=total,synthesized_characters=synthesized,
                    tts_text_complete=False)
            self.update(job, producer_state='interrupted')
        except Exception as exc:
            # Retain failed no-PCM lifecycle; never invent a first-PCM event.
            if tts_admitted and not job.row.get('tts_drain_completed'):
                job.output_stop.set()
                self.emit(job, RuntimeEvent.FLUSH_PCM, reason='tts_failed')
                self.emit(job, RuntimeEvent.TTS_FAILED, reason='tts_failed')
            self.update(job, producer_state='failed',
                error_code=str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        finally:
            if job.spool is not None:
                job.spool.finish(False)
                if job.pump_thread is not None:
                    job.pump_thread.join()
                job.spool.close()
            tts_receipt = tts_calls[0] if len(tts_calls) == 1 else ({
                'state': 'settled' if all(call.get('state') == 'settled' for call in tts_calls) else 'unknown',
                'request_count': len(tts_calls),
                'charged_micro': sum(call.get('charged_micro', 0) for call in tts_calls),
                'output_pcm_bytes': total, 'output_audio_seconds': total/48000,
                'reservation_ids': [call.get('reservation_id') for call in tts_calls],
                'network': 'direct'} if tts_calls else None)
            self.update(job, asr_call=deepcopy(voice.last_asr),
                model_call=deepcopy(getattr(model, 'last_call', None) if model is not None else
                    (job.initiative['receipt'] if job.row.get('origin')=='initiative' else None)),
                model_failure=deepcopy(getattr(model, 'last_failure', None)),
                capability_calls=deepcopy(getattr(model,'last_calls',[])),
                sources=deepcopy(getattr(model,'last_sources',[])),
                workbuddy_result=deepcopy(getattr(model,'last_workbuddy_result',None)),
                tts_call=tts_receipt, tts_calls=tts_calls, producer_end_monotonic=time.monotonic())
            try:
                if model is not None:
                    model.close()
            finally:
                job.producer_done.set()
                self.notify()

    def begin(self, segment, initiative_ready=None):
        from .voice_capabilities import ManualQuestion, image_receipts
        manual=isinstance(segment,ManualQuestion)
        identifier = uuid.uuid4().hex
        if initiative_ready is not None and not self.initiative.claim(initiative_ready):return
        if not self.runtime.controller.begin_proactive_output(identifier):
            if initiative_ready is not None:
                self.initiative.delivered(initiative_ready,False,False)
                return
            raise VoiceCloudError('voice_realtime_channel_not_listening')
        self.runtime.capture.set_conversation_id(identifier)
        job = VoiceTurn({'id': identifier, 'number': len(self.turns)+1, 'state': 'processing',
            'input_audio_seconds': len(segment.pcm)/32000 if segment is not None and not manual else 0,
            'segment_end_monotonic': segment.end_time if segment is not None and not manual else time.monotonic(),
            'segment_barge_candidate':segment.barge_candidate if segment is not None and not manual else False,
            'input_sha256':sha256(segment.text.encode() if manual else segment.pcm).hexdigest() if segment is not None else None,
            'origin':'initiative' if initiative_ready is not None else 'manual' if manual else 'microphone',
            'images':image_receipts(segment.images) if manual else [],
            'played': False,
            'interrupted': False, 'started_monotonic': time.monotonic()})
        if initiative_ready is not None:
            job.initiative=initiative_ready
            job.row.update(initiative_id=initiative_ready['id'],initiative_reason=initiative_ready['decision']['reason'])
        with self.lock:
            self.active = job
            self.turns.append(job.row)
            history = deepcopy(self.history)
        self.telemetry.record('conversation', 'started', conversation_id=identifier)
        job.thread = threading.Thread(target=self.produce, args=(job, segment, history), daemon=True)
        job.thread.start()
        self.notify()

    def finish(self, job):
        with self.lock:
            if not job.producer_done.is_set():
                raise VoiceCloudError('voice_realtime_producer_not_done')
            completed = (job.row.get('producer_state') == 'completed'
                and not job.interrupted.is_set() and job.playback_done.is_set())
            job.row.update(state='completed' if completed else 'failed',
                elapsed_seconds=round(time.monotonic()-job.row['started_monotonic'], 3))
            self.telemetry.record('conversation', 'completed' if completed else 'failed',
                conversation_id=job.row['id'])
            if job.row.get('reply') and (job.row.get('input') or job.row.get('origin')=='initiative'):
                suffix = '' if completed else '（该语音回复未完整播完，用户没有听完。）'
                if job.row.get('origin')!='initiative':self.history.append({'role':'user','content':job.row['input']})
                self.history.append({'role':'assistant','content':
                    ('（贾维斯主动联系）' if job.row.get('origin')=='initiative' else '')+job.row['reply']+suffix})
            if not completed:
                self.runtime.controller.on_tts_failed({'reason': 'turn_closed'})
            self.active = None
            if job.row.get('reply') and (job.row.get('input') or job.row.get('origin')=='initiative'):
                self.memory_history_ids.add(job.row['id'])
        if self.expression is not None and job.row.get('voice_control'):
            self.expression.remember_control(job.row['voice_control'],completed)
        if self.memory is not None and job.row.get('memory_input_saved'):
            status=self.memory.request('terminal',turn_id=job.row['id'],
                status='completed' if completed else ('interrupted' if job.interrupted.is_set() else 'failed'))
            with self.lock:self.memory_state.update(status)
        if self.initiative is not None and job.row.get('origin')=='initiative':
            self.initiative.delivered(job.initiative,completed,job.interrupted.is_set())
        self.notify()

    def accept(self, segment):
        if self.stop_event.is_set():
            return
        if self.initiative is not None:self.initiative.invalidate_audio()
        if len(self.pending) >= 2:
            raise VoiceCloudError('voice_realtime_input_queue_full')
        # The selected speech/owner policy may already have interrupted playback.
        if self.active is not None and not self.active.playback_done.is_set():
            self.interrupt('verified_new_utterance')
        self.pending.append(segment)

    def submit_question(self, text, images=()):
        from .voice_capabilities import ManualQuestion
        with self.lock:
            if self.status != 'listening' or self.stop_event.is_set():
                raise VoiceCloudError('voice_manual_session_not_started')
            if images and self.capabilities is None:
                raise VoiceCloudError('voice_vision_provider_required')
            question=ManualQuestion(text, tuple(images))
            self.runtime.input_queue.put(question)

    def start(self):
        with self.lock:
            if self.thread is not None or self.stop_event.is_set():
                return
            self.thread = threading.Thread(target=self.run, name='RealtimeCompanion', daemon=True)
            self.thread.start()

    def run_cleanup_only(self):
        """Window closed before Start: do not enter run() or open hardware."""
        try:
            self.stop_event.set()
            self.runtime.stop()
            self.voice.close()
            self.status = 'stopped'
        except Exception as exc:
            self.error = type(exc).__name__
            self.status = 'failed'
        finally:
            self.close_companion_resources()
            self.done.set()
            self.notify()

    def close_companion_resources(self):
        for name,resource in [('initiative',self.initiative),('memory',self.memory),('expression',self.expression)]:
            try:
                if resource is not None:resource.close()
            except Exception as exc:
                self.error=self.error or 'voice_'+name+'_close_'+type(exc).__name__
                self.status='failed'

    def run(self):
        try:
            self.runtime.start(self.session_id)
            if self.initiative is not None:self.initiative.start()
            self.status = 'listening'
            self.notify()
            while not self.stop_event.is_set():
                self.runtime.health()
                job = self.active
                if job is not None and job.producer_done.is_set():
                    if job.row.get('producer_state') == 'failed':
                        raise VoiceCloudError(job.row.get('error_code', 'voice_realtime_turn_failed'))
                    if job.interrupted.is_set() or job.playback_done.is_set():
                        self.finish(job)
                if (self.active is None and self.pending and self.runtime.player.is_batch_idle
                        and (self.initiative is None or not self.initiative.busy)):
                    self.begin(self.pending.popleft())
                try:
                    self.accept(self.runtime.input_queue.get(timeout=.05))
                except queue.Empty:
                    pass
                if (self.initiative is not None and self.active is None and not self.pending
                        and self.runtime.player.is_batch_idle and self.runtime.input_queue.empty()
                        and not getattr(self.runtime.capture,'_speech_frames',[])
                        and not getattr(self.runtime.capture,'_speech_counter',0)):
                    persona=self.expression.persona if self.expression is not None else {'styles':{'warm':'自然温暖'}}
                    ready=self.initiative.poll(self.history,persona,self.memory)
                    if ready is not None:self.begin(None,ready)
        except Exception as exc:
            self.error = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            self.request_stop('session_failed')
        finally:
            self.stop_event.set()
            self.status = 'draining'
            self.interrupt('session_stop')
            # No hardware is kept active while a paid receipt is being drained.
            try:
                self.runtime.stop()
            except Exception as exc:
                self.error = self.error or 'voice_realtime_cleanup_'+type(exc).__name__
            self.notify()
            job = self.active
            if job is not None:
                try:
                    job.thread.join()
                    if job.producer_done.is_set():self.finish(job)
                    else:self.error = 'voice_realtime_receipt_drain_timeout'
                except Exception as exc:
                    self.error=self.error or 'voice_realtime_finalize_'+type(exc).__name__
            try:
                self.voice.close()
            except Exception as exc:
                self.error = self.error or 'voice_realtime_close_'+type(exc).__name__
            self.close_companion_resources()
            self.status = 'failed' if self.error else 'stopped'
            self.done.set()
            self.notify()

    def snapshot(self):
        with self.lock:
            telemetry = self.telemetry.snapshot()
            telemetry['controller']['final_state'] = self.runtime.controller.state.value
            active=self.active
            rendered=getattr(self.runtime.player,'_bytes_rendered',0)
            playback=dict(conversation_id=active.row['id'] if active else None,
                rendered_pcm_bytes=max(0,rendered-active.row.get('rendered_start_bytes',rendered)) if active else 0)
            return {'schema': 1, 'session_id': self.session_id, 'status': self.status,
                'error_code': self.error, 'route': 'doubao-asr-1.0/deepseek-flash/doubao-tts-2.0',
                'network': 'direct', 'turns': deepcopy(self.turns), 'done': self.done.is_set(),
                'pending_segments': len(self.pending), 'telemetry': telemetry,'playback':playback,
                'invariants_final': self.done.is_set(),
                'invariants': InvariantEngine().evaluate(telemetry),
                'memory':deepcopy(self.memory_state),
                'initiative':self.initiative.diagnostics() if self.initiative is not None else {'enabled':False},
                'expression':self.expression.diagnostics() if self.expression is not None else {'enabled':False},
                'audio': self.runtime.diagnostics()}
