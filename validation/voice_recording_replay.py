"""File-frame input adapter for the actual local audio runtime; never opens a mic.

This validation surface can play through the selected physical output device.
It preserves the production Capture worker, AEC, Silero, admission and Player.
It is not an acoustic microphone/echo or human listening acceptance.
"""
from pathlib import Path
import queue
import threading
import time

import numpy as np
from scipy.signal import resample_poly
import soundfile as sf

from agent_service.voice_realtime import AudioRuntime
from agent_service.voice_companion import device_info
from agent_service.voice_interaction import read_interaction
from agent_service.voice_cloud import VoiceCloudError


class RecordingAudioRuntime(AudioRuntime):
    def start(self, session_id):
        if device_info()!=self.device or read_interaction()[1]!=self.mode_info:
            raise VoiceCloudError('recording_runtime_configuration_changed')
        if self.mode!='headphones':
            raise VoiceCloudError('recording_probe_requires_selected_headphones')
        self.player.start()
        self.controller.start_conversation(session_id)
        self.capture.set_conversation_id(session_id)
        self.capture._running=True
        self.capture._thread=threading.Thread(target=self.capture._worker,name='RecordingCaptureWorker',daemon=True)
        self.capture._thread.start()
        self.started=True
        self._file_input_stop=threading.Event()
        self._file_frames=queue.Queue()
        self._file_input_error=None
        self._file_input_thread=threading.Thread(target=self._file_clock,name='RecordingInputClock',daemon=True)
        self._file_input_thread.start()

    def _file_clock(self):
        # A real microphone also produces silence during playback. Keep the AEC
        # reference timeline advancing before/after each injected file.
        deadline=time.monotonic()
        try:
            while not self._file_input_stop.is_set():
                try:frame,done=self._file_frames.get_nowait()
                except queue.Empty:frame,done=np.zeros(480,dtype='<i2'),None
                self.capture._audio_callback(frame.reshape(-1,1),480,None,None)
                if done is not None:done.set()
                deadline+=.03
                time.sleep(max(0,deadline-time.monotonic()))
        except Exception as error:
            self._file_input_error=type(error).__name__

    def health(self):
        gate=getattr(self,'turn_end_gate',None)
        if gate is not None and (gate.error or not gate.running):
            raise VoiceCloudError('recording_turn_detector_failed')
        if (self.backend._degraded or not self.admission.running
                or self.dispatcher.summary()['error_count'] or self.capture._stream is not None):
            raise VoiceCloudError('recording_audio_guard_failed')
        if self.started and (not self.capture._thread.is_alive() or not self.player.running):
            raise VoiceCloudError('recording_audio_worker_stopped')
        if self.capture.dropped_frames:
            raise VoiceCloudError('recording_input_overflow')
        if self.started and (self._file_input_error or not self._file_input_thread.is_alive()):
            raise VoiceCloudError('recording_file_clock_stopped')

    def feed(self, path, *, leading=.4, trailing=1.2):
        data, rate=sf.read(Path(path),dtype='float32',always_2d=True)
        if data.shape[1]!=1:
            raise VoiceCloudError('recording_input_must_be_mono')
        # scipy handles the provided PCM24 and cloned PCM16 without source edits.
        from math import gcd
        divisor=gcd(rate,16000)
        signal=resample_poly(data[:,0],16000//divisor,rate//divisor)
        samples=(np.clip(signal,-1,1)*32767).astype('<i2')
        samples=np.concatenate((np.zeros(int(leading*16000),dtype='<i2'),samples,
            np.zeros(int(trailing*16000),dtype='<i2')))
        deadline=time.monotonic()
        done=threading.Event()
        for offset in range(0,len(samples),480):
            self.health()
            frame=samples[offset:offset+480]
            if len(frame)<480:frame=np.pad(frame,(0,480-len(frame)))
            if hasattr(self,'_file_frames'):
                self._file_frames.put((frame,done if offset+480>=len(samples) else None))
            else:
                self.capture._audio_callback(frame.reshape(-1,1),480,None,None)
                deadline+=.03
                time.sleep(max(0,deadline-time.monotonic()))
        if hasattr(self,'_file_frames'):
            while not done.wait(.1):self.health()

    def stop(self):
        if hasattr(self,'_file_input_stop'):
            self._file_input_stop.set()
            self._file_input_thread.join(2)
        super().stop()

    def diagnostics(self):
        result=super().diagnostics()
        result.update(microphone_opened=False,microphone_active=False,
            input_source='paced_file_frames',physical_speaker_output=True)
        return result
