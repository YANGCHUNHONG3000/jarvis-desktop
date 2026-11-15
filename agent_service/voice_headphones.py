"""User-selected speech-only admission and early interruption for headphones."""
from collections import deque
from dataclasses import replace
import queue
import threading
import time

import numpy as np

from audio.capture import INTERRUPT_ENERGY_THRESHOLD, INTERRUPT_MIN_SPEECH_WINDOWS
from audio.speech_gate import SileroSpeechGate
from utils.logger import get_logger
from utils.queues import AudioQueue, VerifiedAudioQueue

logger = get_logger('headphones_speech')


def speech_windows(gate, pcm):
    gate.reset()
    longest = current = 0
    peak = 0.0
    samples = np.frombuffer(pcm, dtype='<i2')
    for offset in range(0, len(samples)-479, 480):
        frame = samples[offset:offset+480]
        speech, probability = gate.process(frame)
        peak = max(peak, probability)
        rms = float(np.sqrt(np.mean(frame.astype(np.float32)**2)))
        current = current+1 if speech and rms >= INTERRUPT_ENERGY_THRESHOLD else 0
        longest = max(longest, current)
    return longest >= INTERRUPT_MIN_SPEECH_WINDOWS, longest, peak


class SpeechInterruptGate:
    """Keep the original detector; interrupt only after capture owns the prefix."""
    def __init__(self, inner, capture, controller):
        self.inner, self.capture, self.controller = inner, capture, controller
        self.count = 0
        self.interrupts = deque(maxlen=100)
        self.lock = threading.Lock()

    def process(self, pcm):
        speech, probability = self.inner.process(pcm)
        rms = float(np.sqrt(np.mean(np.asarray(pcm, dtype=np.float32)**2)))
        self.count = self.count+1 if speech and rms >= INTERRUPT_ENERGY_THRESHOLD else 0
        if (self.count >= INTERRUPT_MIN_SPEECH_WINDOWS and self.capture.speech_active
                and self.controller.state.value == 'speaking'):
            event = {'monotonic': time.monotonic(), 'conversation_id': self.controller.conversation_id,
                     'speech_windows': self.count, 'speech_probability': float(probability),
                     'identity_verified': False, 'kind': 'speech_interrupt_request'}
            with self.lock:
                self.interrupts.append(event)
            self.controller.on_vad_trigger()
            logger.info('HEADPHONES_SPEECH_INTERRUPT|conv=%s|windows=%s|prob=%.3f|ts=%.6f',
                event['conversation_id'], self.count, probability, event['monotonic'])
        return speech, probability

    def reset(self):
        self.count = 0
        self.inner.reset()

    def matched(self, segment):
        return any(segment.start_time <= row['monotonic'] <= segment.end_time
                   and row['conversation_id'] == segment.conversation_id for row in self.snapshot())

    def snapshot(self):
        with self.lock:
            return list(self.interrupts)


class HeadphoneSpeechWorker:
    """Speech filter, explicitly without a speaker-identity claim."""
    def __init__(self, *, cancel_token, controller, interrupt_gate, gate=None,
                 input_queue=AudioQueue, output_queue=VerifiedAudioQueue):
        self._cancel, self.controller, self.interrupt_gate = cancel_token, controller, interrupt_gate
        self.gate = gate if gate is not None else SileroSpeechGate()
        self.input, self.output = input_queue, output_queue
        self.total_segments = self.verified_segments = self.rejected_segments = 0
        self._thread = None
        self.error = None
        self.last_result = None

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        if not self.gate.available:
            raise ValueError('voice_headphones_speech_model_unavailable')
        self._thread = threading.Thread(target=self.run, name='HeadphoneSpeechAdmission', daemon=True)
        self._thread.start()

    def accept(self, segment):
        if self._cancel.cancelled:
            return False
        self.total_segments += 1
        accepted, windows, peak = speech_windows(self.gate, segment.pcm)
        self.last_result = {'accepted': accepted, 'identity_verified': False,
            'continuous_speech_windows': windows, 'peak_speech_probability': peak,
            'audio_seconds': len(segment.pcm)/32000}
        if not accepted:
            self.rejected_segments += 1
            logger.info('HEADPHONES_FILTER|accepted=False|windows=%s|prob=%.3f', windows, peak)
            return False
        if self._cancel.cancelled:
            return False
        self.verified_segments += 1
        matched = self.interrupt_gate.matched(segment)
        segment = replace(segment, barge_candidate=segment.barge_candidate or matched)
        # Fallback for a segment admitted after the capture-side confirmation.
        if (self.controller.state.value == 'speaking'
                and self.controller.conversation_id == segment.conversation_id):
            self.controller.on_vad_trigger()
        if self._cancel.cancelled:
            return False
        self.output.put_nowait(segment)
        logger.info('HEADPHONES_FILTER|accepted=True|windows=%s|prob=%.3f|barge=%s',
            windows, peak, segment.barge_candidate)
        return True

    def run(self):
        try:
            while not self._cancel.cancelled:
                try:
                    segment = self.input.get(timeout=.2)
                except queue.Empty:
                    continue
                if not self._cancel.cancelled:
                    self.accept(segment)
        except Exception as exc:
            self.error = type(exc).__name__
            logger.error('HEADPHONES_ADMISSION_FAILED|type=%s', self.error)
