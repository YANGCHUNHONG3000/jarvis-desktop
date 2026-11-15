"""Continuous companion admission, interruption and receipt tests: no devices/network."""
from copy import deepcopy
import queue
import threading
import time
from types import SimpleNamespace

import pytest

from controller import ConversationController
from runtime.control_dispatcher import ControlDispatcher
from utils.payloads import AudioSegment, PCMChunk, RuntimeEvent
from agent_service.voice_realtime import (RealtimeConversation, CurrentControllerEvents,
    bounded_history, guarded_player_type)


def wait_for(condition, timeout=2):
    until = time.monotonic()+timeout
    while not condition():
        if time.monotonic() > until:
            pytest.fail('bounded wait timed out')
        time.sleep(.005)


def segment(seconds=1, *, barge=False):
    now = time.monotonic()
    return AudioSegment(b'\1\0'*int(seconds*16000), 16000, now-seconds, now,
                        barge_candidate=barge)


class FakeRuntime:
    def __init__(self):
        self.dispatcher = ControlDispatcher()
        self.controller = ConversationController(dispatcher=self.dispatcher)
        self.dispatcher.register(CurrentControllerEvents(self.controller))
        self.controller.start_conversation('test-ready')
        self.input_queue, self.pcm_queue = queue.Queue(), queue.Queue(200)
        self.capture = SimpleNamespace(set_conversation_id=lambda value: None)
        self.player = SimpleNamespace(is_batch_idle=True)
        self.starts = self.stops = 0

    def attach(self, listener):
        self.dispatcher.register(listener)
        self.dispatcher.register(self)

    def on_control_event(self, event, payload=None):
        if event in (RuntimeEvent.INTERRUPT, RuntimeEvent.FLUSH_PCM):
            while not self.pcm_queue.empty():
                self.pcm_queue.get_nowait()

    def start(self, session_id):
        self.starts += 1
        self.controller.start_conversation(session_id)

    def health(self):
        pass

    def stop(self):
        self.stops += 1

    def diagnostics(self):
        return {'fake_hardware': True, 'starts': self.starts, 'stops': self.stops}


class Voice:
    last_asr = last_tts = None

    def __init__(self, events):
        self.events = events
        self.after_asr = self.after_chunk = lambda: None
        self.failure = None
        self.chunks = [b'\1\0'*240]*3

    def transcribe(self, pcm):
        self.events.append('asr')
        self.last_asr = {'state': 'pending'}
        if self.failure == 'asr':
            raise ValueError('voice_asr_unknown')
        self.after_asr()
        self.last_asr = {'state': 'settled'}
        return '今天想聊聊旅行'

    def synthesize(self, text):
        self.events.append('tts')
        self.last_tts = {'state': 'pending'}
        if self.failure == 'tts':
            raise ValueError('voice_tts_unknown')
        for i, chunk in enumerate(self.chunks):
            self.events.append(('chunk', i))
            yield chunk
            if i == 0:
                self.after_chunk()
        self.last_tts = {'state': 'settled'}
        self.events.append('tts_settled')

    def close(self):
        self.events.append('voice_closed')


def setup_session():
    runtime, events, models = FakeRuntime(), [], []
    voice = Voice(events)

    class Model:
        last_call = last_failure = None
        def __init__(self, **kwargs):
            models.append(self)
            self.after_model = lambda: None
        def reply(self, system, history, text):
            events.append(('model', deepcopy(history)))
            self.last_call = {'state': 'pending'}
            if voice.failure == 'model':
                raise ValueError('model_http_failed')
            self.after_model()
            self.last_call = {'state': 'settled'}
            return '我们可以聊聊你想去的地方。'
        def close(self):
            events.append('model_closed')
    session = RealtimeConversation(runtime, voice=voice, model_factory=Model)
    return session, runtime, voice, events, models


def produce(session, audio=None):
    session.begin(audio or segment())
    job = session.active
    assert job.producer_done.wait(2)
    return job


def playback_complete(session, runtime, job):
    runtime.dispatcher.broadcast(RuntimeEvent.PLAYBACK_DONE, {'conversation_id': job.row['id']})
    session.finish(job)


@pytest.mark.parametrize('seconds', [.8, 2.3, 6.8, 12.0])
def test_variable_utterance_length_has_no_five_second_window(seconds):
    session, runtime, voice, events, _ = setup_session()
    job = produce(session, segment(seconds))
    playback_complete(session, runtime, job)
    assert job.row['input_audio_seconds'] == seconds
    assert job.row['state'] == 'completed'
    assert len([e for e in events if e == 'asr']) == 1


def test_four_turns_keep_context_and_wait_for_physical_playback():
    session, runtime, voice, events, _ = setup_session()
    for i in range(4):
        job = produce(session)
        assert runtime.controller.state.value == 'speaking'
        assert not job.playback_done.is_set()
        assert job.row['state'] == 'processing'
        playback_complete(session, runtime, job)
        assert runtime.controller.state.value == 'listening'
    histories = [e[1] for e in events if isinstance(e, tuple) and e[0] == 'model']
    assert list(map(len, histories)) == [0, 2, 4, 6]
    assert session.snapshot()['telemetry']['conversation'] == {'started': 4, 'completed': 4, 'failed': 0}


def test_idle_session_does_not_call_any_provider_and_stops_listening():
    session, runtime, voice, events, _ = setup_session()
    session.start()
    wait_for(lambda: runtime.starts == 1)
    session.request_stop()
    assert session.done.wait(2)
    assert not any(e in ('asr', 'tts') or isinstance(e, tuple) for e in events)
    assert all(v['status'] == 'PASS' for v in session.snapshot()['invariants'].values())
    assert runtime.stops == 1


def test_close_before_start_never_opens_audio():
    session, runtime, _, events, _ = setup_session()
    session.request_stop()
    session.run_cleanup_only()
    assert runtime.starts == 0 and runtime.stops == 1 and session.done.is_set()
    session.start()
    assert runtime.starts == 0


def test_barge_flushes_old_audio_but_drains_all_paid_tts_and_marks_context():
    session, runtime, voice, events, _ = setup_session()
    voice.after_chunk = lambda: session.interrupt('barge_test')
    job = produce(session)
    assert job.interrupted.is_set() and runtime.pcm_queue.empty()
    assert job.row['control_interrupts'][0]['reason'] == 'barge_in'
    assert job.row['tts_call']['state'] == 'settled'
    assert job.row['tts_drain_completed'] and job.row['generated_pcm_bytes'] == 1440
    assert [e for e in events if isinstance(e, tuple) and e[0] == 'chunk'] == [('chunk', 0), ('chunk', 1), ('chunk', 2)]
    session.finish(job)
    assert job.row['state'] == 'failed' and not job.row['played']
    assert '未完整播完' in session.history[-1]['content']
    assert session.snapshot()['telemetry']['tts'] == {'started': 1, 'done': 1, 'failed': 0}
    assert all(v['status'] == 'PASS' for v in session.snapshot()['invariants'].values())


@pytest.mark.parametrize('stage', ['asr', 'model', 'tts'])
def test_stop_finishes_only_current_admitted_stage(stage):
    session, runtime, voice, events, _ = setup_session()
    if stage == 'asr':
        voice.after_asr = session.request_stop
    elif stage == 'model':
        original_factory = session.model_factory
        def factory(**kwargs):
            model = original_factory(**kwargs)
            model.after_model = session.request_stop
            return model
        session.model_factory = factory
    else:
        voice.after_chunk = session.request_stop
    job = produce(session)
    assert job.interrupted.is_set()
    assert job.row['asr_call']['state'] == 'settled'
    if stage == 'asr':
        assert not any(isinstance(e, tuple) and e[0] == 'model' for e in events)
    if stage != 'tts':
        assert 'tts' not in events
    else:
        assert job.row['tts_call']['state'] == 'settled'
        assert runtime.pcm_queue.empty()


@pytest.mark.parametrize('failure', ['asr', 'model', 'tts'])
def test_unknown_or_failed_stage_stops_session_without_replay(failure):
    session, runtime, voice, events, _ = setup_session()
    voice.failure = failure
    session.start()
    runtime.input_queue.put(segment())
    assert session.done.wait(2)
    assert session.error
    assert len(session.turns) == 1 and session.turns[0]['state'] == 'failed'
    before = deepcopy(events)
    runtime.input_queue.put(segment())
    session.start()
    assert events == before


def test_no_pcm_is_failure_and_never_fabricates_started_or_success():
    session, runtime, voice, _, _ = setup_session()
    voice.chunks = []
    job = produce(session)
    assert job.row['producer_state'] == 'failed' and job.row['error_code'] == 'voice_no_pcm'
    session.finish(job)
    assert job.row['state'] == 'failed' and not job.row['played']
    assert session.snapshot()['telemetry']['tts'] == {'started': 0, 'done': 0, 'failed': 1}
    assert session.snapshot()['invariants']['tts_balance']['status'] == 'FAIL'


def test_next_utterance_waits_until_old_tts_receipt_is_settled():
    session, runtime, voice, events, _ = setup_session()
    blocked, release = threading.Event(), threading.Event()
    def pause():
        blocked.set()
        assert release.wait(2)
    voice.after_chunk = pause
    session.start()
    runtime.input_queue.put(segment())
    assert blocked.wait(2)
    runtime.input_queue.put(segment(barge=True))
    wait_for(lambda: bool(session.pending))
    assert events.count('asr') == 1
    voice.after_chunk = lambda: None
    release.set()
    wait_for(lambda: events.count('asr') == 2)
    assert events.index('tts_settled') < [i for i, e in enumerate(events) if e == 'asr'][1]
    session.request_stop()
    assert session.done.wait(2)


def test_foreign_or_stale_playback_cannot_transition_current_controller():
    session, runtime, _, _, _ = setup_session()
    job = produce(session)
    runtime.dispatcher.broadcast(RuntimeEvent.PLAYBACK_DONE, {'conversation_id': 'old-task'})
    assert runtime.controller.state.value == 'speaking' and not job.playback_done.is_set()
    playback_complete(session, runtime, job)


def test_bounded_input_overflow_is_explicit():
    session, _, _, _, _ = setup_session()
    session.accept(segment())
    session.accept(segment())
    with pytest.raises(ValueError, match='voice_realtime_input_queue_full'):
        session.accept(segment())
    assert len(session.pending) == 2


def test_history_keeps_complete_long_context_for_provider_limit_validation():
    history = [{'role': role, 'content': '汉'*1800} for _ in range(8) for role in ['user', 'assistant']]
    result = bounded_history(history, '继续聊')
    assert len(result) % 2 == 0 and result[0]['role'] == 'user'
    assert result == history and result is not history and history[0]['content'] == '汉'*1800


def test_dequeued_old_pcm_cannot_reappear_after_flush(monkeypatch):
    from utils import queues
    session, runtime, _, _, _ = setup_session()
    monkeypatch.setattr(queues, 'PCMQueue', runtime.pcm_queue)
    import audio.player as player_module
    monkeypatch.setattr(player_module, 'PCMQueue', runtime.pcm_queue)
    player = guarded_player_type()(dispatcher=runtime.dispatcher)
    player.guard = session
    job = produce(session)
    already_dequeued = runtime.pcm_queue.get_nowait()
    session.interrupt('test')
    player.on_control_event(RuntimeEvent.INTERRUPT, {'conversation_id': job.row['id']})
    player._ingest_pcm_chunk(already_dequeued)
    assert player._cache_size() == 0 and player.is_batch_idle


def test_delayed_old_monitor_reset_cannot_erase_new_batch():
    session, runtime, _, _, _ = setup_session()
    player = guarded_player_type()(dispatcher=runtime.dispatcher)
    player.guard = session
    player._active_conversation_id = 'new-task'
    player._batch_open = True
    player.completion.conversation_id = 'old-task'
    player._reset_playback_batch_state(reason='playback_done')
    assert player._batch_open and player._active_conversation_id == 'new-task'


def test_pcm_queue_overflow_still_drains_provider():
    session, runtime, voice, events, _ = setup_session()
    runtime.pcm_queue = queue.Queue(1)
    job = produce(session)
    assert job.row['producer_state'] == 'failed'
    assert job.row['tts_call']['state'] == 'settled' and 'tts_settled' in events
    assert runtime.pcm_queue.empty()


def test_long_reply_spools_complete_audio_with_bounded_prefetch():
    session, runtime, voice, events, _ = setup_session()
    voice.chunks = [b'\1\0'*48000]*100  # 200s, no actual sound device.
    consumed = [0]
    peak = [0]
    stop = threading.Event()
    def consume():
        while not stop.is_set():
            try:
                item = runtime.pcm_queue.get(timeout=.05)
            except queue.Empty:
                continue
            with runtime.pcm_queue.mutex:
                peak[0] = max(peak[0], sum(len(x.data) for x in runtime.pcm_queue.queue))
            consumed[0] += len(item.data)
            if item.is_last:
                runtime.dispatcher.broadcast(RuntimeEvent.PLAYBACK_DONE, {'conversation_id': item.conversation_id})
    reader = threading.Thread(target=consume)
    reader.start()
    session.start()
    runtime.input_queue.put(segment())
    wait_for(lambda: session.turns and session.turns[-1].get('state') == 'completed', timeout=5)
    assert consumed[0] == session.turns[0]['generated_pcm_bytes'] == 9600000
    assert session.turns[0]['queued_pcm_bytes'] == 9600000
    assert peak[0] <= 24000*2*3+4800
    assert session.turns[0]['audio_buffer'] == 'temporary_file'
    session.request_stop()
    assert session.done.wait(2)
    stop.set(); reader.join(1)


def test_playback_does_not_expire_at_old_total_wait_limit(monkeypatch):
    from agent_service import voice_realtime as realtime
    session, runtime, _, _, _ = setup_session()
    session.start()
    runtime.input_queue.put(segment())
    wait_for(lambda: session.active is not None and session.active.producer_done.is_set())
    job = session.active
    current = time.monotonic()
    monkeypatch.setattr(realtime, 'time', SimpleNamespace(monotonic=lambda: current+300, sleep=time.sleep))
    time.sleep(.15)
    assert not session.done.is_set() and session.error is None
    runtime.dispatcher.broadcast(RuntimeEvent.PLAYBACK_DONE, {'conversation_id': job.row['id']})
    wait_for(lambda: job.row.get('state') == 'completed')
    session.request_stop()
    assert session.done.wait(2)


def test_disk_failure_stops_audio_but_finishes_known_tts_receipt(monkeypatch):
    from agent_service import voice_realtime as realtime
    def fail(self, data):
        raise OSError('offline disk failure')
    monkeypatch.setattr(realtime.ReplyAudioSpool, 'append', fail)
    session, runtime, voice, events, _ = setup_session()
    job = produce(session)
    assert job.row['producer_state'] == 'failed'
    assert job.row['error_code'] == 'voice_audio_buffer_failed'
    assert job.row['tts_call']['state'] == 'settled' and 'tts_settled' in events
    assert runtime.pcm_queue.empty()


def long_reply_session():
    session, runtime, voice, events, models = setup_session()
    reply = '这是一段完整的故事，我们继续向前走。'*100
    original_factory, synthesize = session.model_factory, voice.synthesize
    def factory(**kwargs):
        model = original_factory(**kwargs)
        model.reply = lambda *args: reply
        return model
    parts = []
    def synthesize_part(text):
        parts.append(text)
        yield from synthesize(text)
    session.model_factory, voice.synthesize = factory, synthesize_part
    return session, runtime, voice, events, parts, reply


def test_long_text_parts_are_all_spoken_with_one_logical_tts_lifecycle():
    session, runtime, voice, events, parts, reply = long_reply_session()
    job = produce(session)
    assert ''.join(parts) == reply and len(parts) > 1
    assert job.row['tts_call']['state'] == 'settled'
    assert job.row['tts_call']['request_count'] == len(parts)
    assert job.row['tts_text_complete'] and job.row['synthesized_characters'] == len(reply)
    assert session.snapshot()['telemetry']['tts'] == {'started': 1, 'done': 1, 'failed': 0}
    playback_complete(session, runtime, job)


def test_barge_drains_current_part_but_never_requests_remaining_text():
    session, runtime, voice, events, parts, reply = long_reply_session()
    voice.after_chunk = lambda: session.interrupt('barge_test')
    job = produce(session)
    assert len(parts) == 1 and job.row['tts_call']['state'] == 'settled'
    assert not job.row['tts_text_complete'] and job.row['synthesized_characters'] < len(reply)
    assert runtime.pcm_queue.empty()


def test_long_tts_waits_for_playback_prefetch_and_can_be_stopped_without_next_call():
    session, runtime, voice, events, parts, reply = long_reply_session()
    runtime.player._bytes_rendered = 0
    voice.chunks = [b'\1\0'*48000]*3
    session.begin(segment())
    job = session.active
    wait_for(lambda: events.count('tts_settled') == 1)
    assert len(parts) == 1 and not job.producer_done.is_set()
    session.interrupt('user_barge')
    assert job.producer_done.wait(2)
    assert len(parts) == 1 and job.row['tts_call']['state'] == 'settled'


@pytest.mark.parametrize('speech_frames', [30, 225])
def test_actual_capture_endpoint_waits_for_silence_not_fixed_five_seconds(monkeypatch, speech_frames):
    import numpy as np
    import audio.capture as capture_module
    from audio.ringbuffer import RingBuffer
    monkeypatch.setattr(capture_module, 'select_input_device', lambda *args: 0)
    clock = [0.0]
    monkeypatch.setattr(capture_module, 'time', SimpleNamespace(monotonic=lambda: clock[0], perf_counter=time.perf_counter))
    output = queue.Queue()
    monkeypatch.setattr(capture_module, '_output_queue', lambda: output)
    capture = capture_module.Capture(RingBuffer())
    capture.MAX_SPEECH_MS = 25000
    frames = iter([0]*20+[1000]*speech_frames+[0]*40)
    class Feed:
        def get(self, **kwargs):
            try:
                value = next(frames)
            except StopIteration:
                capture._running = False
                raise queue.Empty
            clock[0] += .03
            if value == 1000:
                assert output.empty(), 'utterance was cut while speech continued'
            return np.full(480, value, dtype=np.int16)
    monkeypatch.setattr(capture_module, 'RawAudioQueue', Feed())
    capture._running = True
    capture._worker()
    assert output.qsize() == 1
    audio = output.get_nowait()
    assert speech_frames*.03 <= len(audio.pcm)/32000 < speech_frames*.03+1


def test_barge_drains_actual_doubao_generator_and_settles_same_ledger(tmp_path, monkeypatch):
    import base64
    import json
    import requests
    from agent_service import voice_cloud as vc
    permit = tmp_path/'voice.json'
    permit.write_text(json.dumps({'schema': 1, 'authorized': True, 'llm': 'deepseek-flash',
        'asr_resource': vc.ASR_RESOURCE, 'tts_resource': 'seed-tts-2.0',
        'speaker': vc.SPEAKER, 'network': 'direct'}), encoding='utf-8')
    monkeypatch.setattr(vc, '_key', lambda path: 'offline-test-only')
    def line(code, data=None, units=None):
        frame = {'code': code}
        if data is not None:
            frame['data'] = base64.b64encode(data).decode()
        if units is not None:
            frame['usage'] = {'text_words': units}
        return b'data: '+json.dumps(frame).encode()+b'\n'
    class Response:
        status_code, headers = 200, {}
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def iter_content(self, **kwargs):
            yield line(0, b'\1\0'*240)
            yield line(0, b'\2\0'*240)
            yield line(20000000, units=16)
    class HTTP:
        trust_env, proxies = False, {}
        cookies = requests.cookies.RequestsCookieJar()
        def post(self, *args, **kwargs): return Response()
        def close(self): pass
    voice = vc.DoubaoVoice(voice_permission=permit, ledger_path=tmp_path/'budget.db',
        session=HTTP(), prices=SimpleNamespace(check=lambda: {}))
    voice.transcribe = lambda pcm: '请陪我聊聊'
    original = voice.synthesize
    session, runtime, _, _, _ = setup_session()
    session.voice = voice
    def interrupted(text):
        for index, pcm in enumerate(original(text)):
            yield pcm
            if index == 0:
                session.interrupt('verified_barge')
    voice.synthesize = interrupted
    job = produce(session)
    assert job.row['tts_call']['state'] == 'settled'
    assert voice.tts_ledger.snapshot()['held_micro'] == 0
    assert job.row['generated_pcm_bytes'] == 960 and runtime.pcm_queue.empty()
    session.finish(job)
    assert session.snapshot()['telemetry']['tts'] == {'started': 1, 'done': 1, 'failed': 0}


class MemoryFixture:
    initial={'history':[{'role':'user','content':'我喜欢乌龙茶。'},{'role':'assistant','content':'记下了。'}],
        'turn_ids':['previous-turn'],'stored_turns':1,'index_pending':0,'cloud_calls':0}
    def __init__(self):self.requests=[];self.closed=False;self.on_recall=lambda:None;self.fail_begin=False
    def request(self,operation,**kwargs):
        self.requests.append((operation,deepcopy(kwargs)))
        if operation=='begin' and self.fail_begin:raise ValueError('memory_fixture_write_failed')
        if operation=='recall':
            self.on_recall()
            return {'retrieved':[{'turn_id':'older-turn','user':'我养绿萝。','assistant':None}], 'elapsed_ms':.5}
        return {'stored_turns':2,'index_pending':0,'cloud_calls':0}
    def close(self):self.closed=True


def memory_session():
    original,_,voice,events,models=setup_session()
    runtime=FakeRuntime();memory=MemoryFixture();seen=[]
    def factory(**kwargs):
        model=original.model_factory(**kwargs);reply=model.reply
        def observed(system,history,text,**options):
            seen.append(deepcopy(options));return reply(system,history,text)
        model.reply=observed;return model
    session=RealtimeConversation(runtime,voice=voice,model_factory=factory,memory=memory)
    return session,runtime,voice,memory,events,models,seen


def test_persistent_memory_restores_context_and_supplies_recall_to_same_model_call():
    session,runtime,_,memory,events,models,seen=memory_session()
    job=produce(session);playback_complete(session,runtime,job)
    assert len(models)==1 and next(event[1] for event in events if isinstance(event,tuple) and event[0]=='model')==MemoryFixture.initial['history']
    assert seen[0]['memory_context']['retrieved'][0]['turn_id']=='older-turn'
    assert [op for op,_ in memory.requests]==['begin','recall','reply','terminal']
    assert memory.requests[-1][1]['status']=='completed'
    assert {'previous-turn',job.row['id']}==set(memory.requests[1][1]['exclude_ids'])
    assert session.snapshot()['memory']['restored_turns']==1 and job.row['memory_reply_saved']


def test_new_topic_clears_working_context_without_deleting_archive():
    session,_,_,memory,_,_,_=memory_session()
    session.new_topic()
    assert session.history==[] and session.memory_history_ids==set()
    assert memory.initial['history']==MemoryFixture.initial['history'] and not memory.requests
    assert session.snapshot()['memory']['new_topic']


def test_interrupt_during_local_recall_prevents_the_next_paid_stage():
    session,_,_,memory,events,models,_=memory_session()
    memory.on_recall=lambda:session.interrupt('during_local_recall')
    job=produce(session)
    assert job.row['producer_state']=='interrupted' and not models and 'tts' not in events
    session.finish(job)
    assert memory.requests[-1][1]['status']=='interrupted'


def test_memory_input_write_failure_prevents_model_and_audio_calls():
    session,_,_,memory,events,models,_=memory_session();memory.fail_begin=True
    job=produce(session)
    assert job.row['producer_state']=='failed' and not models and 'tts' not in events
    assert not job.row.get('memory_input_saved')


def test_prestart_cleanup_closes_memory_even_if_voice_close_fails():
    session,runtime,voice,memory,_,_,_=memory_session()
    def fail():raise ValueError('close_fixture_failed')
    voice.close=fail
    session.run_cleanup_only()
    assert memory.closed and session.done.is_set() and runtime.starts==0


def test_window_prepare_failure_releases_memory_despite_audio_cleanup_failure(monkeypatch):
    from agent_service import voice_realtime_window as window
    events=queue.Queue();closed=[]
    class Runtime:
        mode_info={'fixture':True}
        def __init__(self,device):pass
        def prepare(self):pass
        def stop(self):raise RuntimeError('audio close failed')
    class Memory:
        def close(self):closed.append(True)
    def fail_engine(*args,**kwargs):raise ValueError('engine initialization failed')
    monkeypatch.setattr(window,'AudioRuntime',Runtime)
    monkeypatch.setattr(window,'VoiceMemory',Memory)
    monkeypatch.setattr(window,'VoiceExpression',lambda:SimpleNamespace(prepare=lambda:None,close=lambda:None))
    monkeypatch.setattr(window,'RealtimeConversation',fail_engine)
    app=window.RealtimeWindow.__new__(window.RealtimeWindow)
    app.device={};app.interaction_info={'fixture':True};app.memory=None;app.events=events
    app.initiative_store=object()
    app.capabilities=None
    app.prepare()
    assert closed==[True] and events.get_nowait()=='preparation_failed'
    assert 'engine initialization failed' in app.preparation_error and 'audio_cleanup_RuntimeError' in app.preparation_error


@pytest.mark.parametrize('interrupt',[False,True])
def test_proactive_uses_original_audio_lifecycle_without_asr_or_fake_user(tmp_path,interrupt):
    from test_voice_initiative import service,review,answer
    agent,calls=service(tmp_path,output=answer('speak'));agent.start();ready=review(agent)
    session,runtime,voice,events,models=setup_session();session.initiative=agent
    if interrupt:voice.after_chunk=lambda:session.interrupt('user_barge')
    session.begin(None,ready);job=session.active;assert job.producer_done.wait(2)
    if interrupt:session.finish(job)
    else:playback_complete(session,runtime,job)
    assert job.row['origin']=='initiative' and job.row['input']==''
    assert 'asr' not in events and not models and len(calls)==1 and 'tts_settled' in events
    assert job.row['model_call']['state']=='settled' and job.row['tts_call']['state']=='settled'
    assert len(session.history)==1 and session.history[0]['role']=='assistant'
    assert job.row['state']==('failed' if interrupt else 'completed')
    assert runtime.controller.state.value=='listening'
    assert all(x['status']=='PASS' for x in session.snapshot()['invariants'].values())
    agent.close()


def test_quiet_before_tts_admission_makes_no_cloud_speech_or_pcm(tmp_path):
    from test_voice_initiative import service,review,answer
    agent,_=service(tmp_path,output=answer('speak'));agent.start();ready=review(agent)
    session,runtime,voice,events,models=setup_session();session.initiative=agent
    original=session.produce
    def quiet_first(*args):agent.hush();original(*args)
    session.produce=quiet_first
    session.begin(None,ready);job=session.active;assert job.producer_done.wait(2);session.finish(job)
    assert 'tts' not in events and 'asr' not in events
    assert job.row['state']=='failed' and agent.context()['quiet_active']
    assert all(x['status']=='PASS' for x in session.snapshot()['invariants'].values())
    agent.close()


def test_exact_quiet_voice_request_stops_after_asr_without_llm_or_tts(tmp_path):
    from test_voice_initiative import service
    agent,_=service(tmp_path);session,runtime,voice,events,models=setup_session();session.initiative=agent
    def transcribe(pcm):voice.last_asr={'state':'settled'};events.append('asr');return '别打扰我'
    voice.transcribe=transcribe
    job=produce(session);session.finish(job)
    assert agent.context()['quiet_active'] and not models and events==['asr']
    assert job.row['quiet_requested'] and job.row['state']=='failed'
    assert all(x['status']=='PASS' for x in session.snapshot()['invariants'].values())
    agent.close()


def test_inflight_strategy_drains_before_real_user_asr_admission(tmp_path):
    from test_voice_initiative import service,answer
    entered=threading.Event();release=threading.Event()
    def hook():entered.set();assert release.wait(2)
    agent,calls=service(tmp_path,output=answer('speak'),hook=hook)
    session,runtime,voice,events,models=setup_session();session.initiative=agent
    # Keep the normal fake model compatible with optional strategy metadata.
    class UserModel:
        last_call={'state':'settled'};last_failure=None;last_initiative=None
        def __init__(self,**kwargs):pass
        def reply(self,*args,**kwargs):
            from test_voice_initiative import control
            self.last_initiative=control();return '我在听。'
        def close(self):pass
    session.model_factory=UserModel
    session.start();wait_for(lambda:agent.scheduler is not None and agent.scheduler.armed is not None);agent.scheduler.fire()
    assert entered.wait(1)
    runtime.input_queue.put(segment())
    wait_for(lambda:len(session.pending)==1)
    assert 'asr' not in events and not session.turns
    release.set();wait_for(lambda:session.active is not None and session.active.producer_done.is_set())
    job=session.active;assert job.row['origin']=='microphone' and len(calls)==1
    runtime.dispatcher.broadcast(RuntimeEvent.PLAYBACK_DONE,{'conversation_id':job.row['id']})
    wait_for(lambda:session.active is None)
    session.request_stop();assert session.done.wait(2)
    assert len(session.turns)==1 and session.turns[0]['state']=='completed'


def test_rejected_initiative_metadata_never_speaks_or_saves_a_false_promise(tmp_path):
    from test_voice_initiative import service
    agent,_=service(tmp_path);session,runtime,voice,events,models=setup_session();session.initiative=agent
    class RejectedModel:
        last_call={'state':'settled'};last_failure=None;last_initiative=None
        def __init__(self,**kwargs):pass
        def reply(self,*args,**kwargs):return '我会在明天下午四点提醒你。'
        def close(self):pass
    session.model_factory=RejectedModel
    job=produce(session);session.finish(job)
    assert job.row['state']=='failed' and job.row['error_code']=='voice_initiative_feedback_rejected'
    assert job.row['initiative_feedback_error']=='voice_initiative_feedback_invalid'
    assert 'tts' not in events and not session.history and not job.row.get('memory_reply_saved')
    assert agent.context()['review_hold'] and agent.context()['next_review_at'] is None
    assert all(v['status']=='PASS' for v in session.snapshot()['invariants'].values())
    agent.close()


def test_snapshot_playback_is_scoped_to_active_turn_and_is_read_only():
    session,runtime,voice,events,models=setup_session()
    runtime.player._bytes_rendered=10000
    session.active=SimpleNamespace(row=dict(id='one',rendered_start_bytes=8000))
    first=session.snapshot()['playback'];assert first==dict(conversation_id='one',rendered_pcm_bytes=2000)
    assert runtime.player._bytes_rendered==10000 and session.active.row==dict(id='one',rendered_start_bytes=8000)
    session.active=None
    assert session.snapshot()['playback']==dict(conversation_id=None,rendered_pcm_bytes=0)


def test_disabled_initiative_during_model_reply_cannot_speak_a_stale_promise(tmp_path):
    from test_voice_initiative import service,control
    agent,_=service(tmp_path);session,runtime,voice,events,models=setup_session();session.initiative=agent
    class StaleModel:
        last_call={'state':'settled'};last_failure=None;last_initiative=None
        def __init__(self,**kwargs):pass
        def reply(self,*args,**kwargs):
            self.last_initiative=control();agent.store.enable(False)
            return '明天下午四点我会主动来提醒你。'
        def close(self):pass
    session.model_factory=StaleModel
    job=produce(session);session.finish(job)
    assert job.row['state']=='failed' and job.row['error_code']=='voice_initiative_feedback_rejected'
    assert job.row['initiative_feedback_error']=='voice_initiative_feedback_stale'
    assert 'tts' not in events and not session.history and not agent.context()['enabled']
    agent.close()


def expression_session():
    from agent_service.voice_expression import load_persona
    session,runtime,voice,events,models=setup_session();persona=load_persona()[0];seen=[];controls=[]
    class Expression:
        def __init__(self):self.closed=False
        def begin(self,pcm):events.append('acoustic_begin');return 'ticket-current'
        def context(self,ticket,text):
            assert ticket=='ticket-current';return {'status':'observed','emotion_hint':'neutral','ser_confidence':None,'ticket_id':ticket}
        def system(self):return persona['persona_prompt']
        def tts_control(self,control):return {'speech_rate':control['speech_rate'],'context_text':persona['styles'][control['style']]}
        def diagnostics(self):return {'fixture':True}
        def remember_control(self,*args):pass
        def close(self):self.closed=True
    expression=Expression();expression.persona=persona;session.expression=expression
    old_factory=session.model_factory
    def factory(**kwargs):
        model=old_factory(**kwargs);original=model.reply
        def reply(system,history,text,**options):
            seen.append(deepcopy(options));model.last_voice_control={'style':'soothing','speech_rate':-8,'status':'valid'}
            original(system,history,text);return '这是完整长回复。'*60
        model.reply=reply;return model
    session.model_factory=factory;old_tts=voice.synthesize
    def synthesize(text,**kwargs):
        controls.append(deepcopy(kwargs));yield from old_tts(text)
    voice.synthesize=synthesize
    return session,runtime,voice,events,models,seen,controls,expression


def test_audio_cue_overlaps_asr_and_control_applies_to_every_complete_text_part():
    session,runtime,_,events,models,seen,controls,_=expression_session()
    job=produce(session);playback_complete(session,runtime,job)
    assert events.index('acoustic_begin')<events.index('asr')
    assert len(models)==1 and seen[0]['acoustic_context']['ticket_id']=='ticket-current'
    assert seen[0]['voice_persona']['id']=='jarvis_reliable_friend_v1'
    assert len(controls)>1 and all(c['voice_control']['speech_rate']==-8 for c in controls)
    assert job.row['tts_text_complete'] and job.row['state']=='completed'
    assert '[voice:' not in session.history[-1]['content']


def test_interrupt_during_optional_cue_wait_does_not_admit_llm_or_tts():
    session,_,_,events,models,_,controls,expression=expression_session()
    expression.context=lambda *args:(session.interrupt('during_cue_wait') or {'status':'late_ignored'})
    job=produce(session)
    assert job.row['producer_state']=='interrupted' and controls==[]
    assert not any(isinstance(e,tuple) and e[0]=='model' for e in events)


def test_prestart_close_releases_acoustic_worker_when_voice_cleanup_fails():
    session,_,voice,_,_,_,_,expression=expression_session()
    def fail():raise ValueError('fixture close')
    voice.close=fail;session.run_cleanup_only()
    assert expression.closed and session.done.is_set()


def test_expressive_barge_drains_current_request_and_never_admits_later_parts():
    session,runtime,voice,_,_,_,controls,_=expression_session()
    voice.after_chunk=lambda:session.interrupt('expression_barge_fixture')
    job=produce(session)
    assert len(controls)==1 and len(job.row['tts_calls'])==1
    assert job.row['tts_calls'][0]['state']=='settled' and not job.row['tts_text_complete']
    assert job.row['generated_pcm_bytes']==1440 and runtime.pcm_queue.empty()
    session.finish(job)
    assert job.row['state']=='failed' and job.row['interrupted']


def test_terminal_local_failure_still_releases_companion_resources():
    session,runtime,_,_,_,_,_,expression=expression_session()
    session.start();runtime.input_queue.put(segment())
    wait_for(lambda:session.active is not None and session.active.producer_done.is_set())
    def fail(job):raise ValueError('terminal local fixture')
    session.finish=fail;session.request_stop('fixture_finished')
    assert session.done.wait(2) and expression.closed
    assert session.status=='failed' and session.error=='voice_realtime_finalize_ValueError'


def cloud_emotion_session(utterances):
    from hashlib import sha256
    from agent_service.voice_expression import VoiceExpression
    from agent_service.voice_emotion import parse_emotion
    session,runtime,voice,events,models,seen,controls,_=expression_session()
    session.expression=VoiceExpression();options=[];original=voice.transcribe
    def transcribe(pcm,**kwargs):
        options.append(kwargs);assert kwargs['emotion'] is True
        text=original(pcm);digest=sha256(pcm).hexdigest();identifier=kwargs['request_id']
        voice.last_asr=dict(state='settled',request_id=identifier,input_sha256=digest,emotion_requested=True,
            emotion=parse_emotion({'utterances':utterances},request_id=identifier,pcm_sha256=digest,audio_seconds=len(pcm)/32000))
        return text
    voice.transcribe=transcribe
    return session,runtime,voice,events,models,seen,controls,options


@pytest.mark.parametrize('utterances,hint',[(None,'unknown'),([{'additions':{'emotion':'angry'}}],'angry'),
    ([{'additions':{'emotion':'sad'}},{'additions':{'emotion':'happy'}}],'unknown')])
def test_cloud_emotion_or_missing_metadata_reaches_one_original_model_call(utterances,hint):
    session,runtime,_,events,models,seen,controls,options=cloud_emotion_session(utterances)
    job=produce(session);playback_complete(session,runtime,job)
    assert len(options)==len(models)==1 and events.count('asr')==1
    context=seen[0]['acoustic_context'];assert context['emotion_hint']==hint
    assert context['ticket_id']==options[0]['request_id'] and context['source']=='doubao-asr-emotion'
    assert job.row['tts_text_complete'] and job.row['state']=='completed' and controls
    assert '[voice:' not in session.history[-1]['content'] and 'acoustic_context' not in session.history[-1]['content']


def test_interrupt_after_cloud_asr_does_not_admit_llm_or_tts():
    session,_,voice,events,models,_,controls,options=cloud_emotion_session([{'additions':{'emotion':'angry'}}])
    voice.after_asr=lambda:session.interrupt('during_cloud_asr')
    job=produce(session)
    assert len(options)==1 and voice.last_asr['state']=='settled'
    assert job.row['producer_state']=='interrupted' and models==[] and controls==[]
