"""Diagnostic timestamps only. No audio state, permissions or cloud requests."""
import math
import queue
import time

from utils.payloads import RuntimeEvent


def endpoint_timing(segment_end,events):
    candidates=[]
    for event in events:
        if event.get('kind')!='end':continue
        try:
            last=float(event['key'][1]);silence=float(event['silence_ms'])/1000
            if not all(math.isfinite(x) for x in (last,silence)) or silence<0:continue
            distance=abs(last+silence-segment_end)
            if distance<=.035:candidates.append((distance,last,silence,event.get('reason')))
        except (KeyError,TypeError,ValueError,IndexError):continue
    if len(candidates)!=1:return dict(endpoint_observed=False)
    _,last,silence,reason=candidates[0]
    return dict(endpoint_observed=True,last_vad_speech_frame_monotonic=last,
                endpoint_silence_seconds=silence,endpoint_reason=reason,
                scope='Last positive VAD frame, not the final spoken phoneme or microphone ADC timestamp.')


def dac_delay(time_info):
    try:
        if isinstance(time_info,dict):value=float(time_info['outputBufferDacTime'])-float(time_info['currentTime'])
        else:value=float(time_info.outputBufferDacTime)-float(time_info.currentTime)
        return value if math.isfinite(value) and value>=0 else None
    except (AttributeError,KeyError,TypeError,ValueError):return None


def apply_timing_events(turns,events):
    pending=[]
    while True:
        try:pending.append(events.get_nowait())
        except queue.Empty:break
    if not pending:return
    by_id={row['id']:row for row in turns}
    for event in pending:
        row=by_id.get(event['conversation_id'])
        if row is None:continue
        timing=row.setdefault('timing',{})
        if event['kind']=='flush':timing.setdefault('flushes',[]).append(event)
        else:timing.setdefault(event['kind'],event)
        last=timing.get('last_vad_speech_frame_monotonic')
        pcm=row.get('first_pcm_monotonic')
        if pcm is not None:
            timing['segment_end_to_source_pcm_seconds']=round(pcm-row['segment_end_monotonic'],6)
            if last is not None:timing['last_vad_frame_to_source_pcm_seconds']=round(pcm-last,6)
        signal=timing.get('first_device_nonzero',{}).get('estimated_dac_monotonic')
        first=timing.get('first_device_buffer',{}).get('estimated_dac_monotonic')
        if signal is not None:
            if last is not None:timing['last_vad_frame_to_estimated_dac_signal_seconds']=round(signal-last,6)
            if first is not None:timing['device_leading_silence_seconds']=round(max(0,signal-first),6)
        interrupt=row.get('interrupt_monotonic')
        if interrupt is not None and event['kind']=='flush':
            timing['control_to_flush_seconds']=round(max(0,event['monotonic']-interrupt),6)
            tail=event.get('estimated_dac_quiet_monotonic')
            if tail is not None:timing['control_to_estimated_dac_quiet_seconds']=round(max(0,tail-interrupt),6)


class VoiceTimingProbe:
    """Validation-only tap around original callbacks, no device/model substitute.

    If an outer test wrapper mutes output, nonzero DAC times describe the PCM
    before that wrapper zeroes it. They are explicitly not human hearing times.
    """
    def __init__(self,runtime,*,muted_output=False):
        self.runtime=runtime;self.events=queue.SimpleQueue();self.first_buffer=None;self.first_signal=None
        self.clock_valid=False
        self.output_underflows=0
        player=runtime.player;original_audio=player._audio_callback;original_control=player.on_control_event
        def audio(outdata,frames,time_info,status):
            if getattr(status,'output_underflow',False):self.output_underflows+=1
            conv=player._active_conversation_id;before=player._bytes_rendered;at=time.monotonic()
            original_audio(outdata,frames,time_info,status)
            if not conv or conv!=player._active_conversation_id or player._bytes_rendered<=before:return
            delay=dac_delay(time_info);self.clock_valid=delay is not None
            def event(kind,offset=0):
                self.events.put(dict(kind=kind,conversation_id=conv,monotonic=at,
                    estimated_dac_monotonic=at+delay+offset/player._sample_rate if delay is not None else None,
                    before_hardware_mute=muted_output,offset_samples=offset))
            if self.first_buffer!=conv:self.first_buffer=conv;event('first_device_buffer')
            if self.first_signal!=conv:
                positions=outdata.reshape(-1).nonzero()[0]
                if len(positions):self.first_signal=conv;event('first_device_nonzero',int(positions[0]))
        def control(event,payload=None):
            conv=player._active_conversation_id or (payload or {}).get('conversation_id')
            tail=player._render_until;valid=self.clock_valid
            original_control(event,payload)
            if event in (RuntimeEvent.INTERRUPT,RuntimeEvent.FLUSH_PCM):
                at=time.monotonic();self.first_buffer=self.first_signal=None;self.clock_valid=False
                if conv:self.events.put(dict(kind='flush',conversation_id=conv,monotonic=at,
                    estimated_dac_quiet_monotonic=max(tail,at) if tail>0 and valid else None,
                    estimate_scope='Queued pre-flush audio; an in-flight callback may race. Not human hearing.'))
        player._audio_callback=audio;player.on_control_event=control

    def enrich(self,snapshot):
        for row in snapshot['turns']:
            row.setdefault('timing',{}).update(endpoint_timing(row['segment_end_monotonic'],
                self.runtime.turn_end_gate.diagnostics()['events']))
        apply_timing_events(snapshot['turns'],self.events)
        requests=(self.runtime.speech_interrupt_gate.snapshot() if self.runtime.speech_interrupt_gate is not None else [])
        for row in snapshot['turns']:
            matching=[e for e in requests if e['conversation_id']==row['id']]
            flushes=row['timing'].get('flushes',[])
            if matching and flushes:
                request=matching[-1]['monotonic'];flush=flushes[-1]
                row['timing']['speech_interrupt_request_to_flush_seconds']=round(max(0,flush['monotonic']-request),6)
                row['timing']['speech_interrupt_request_monotonic']=request
        snapshot['timing_scope']='Last positive VAD frame / source PCM / pre-mute DAC estimate; not last phoneme or human hearing.'
        snapshot['timing_output_underflows']=self.output_underflows
        return snapshot
