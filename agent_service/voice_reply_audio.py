"""Disk-backed PCM stream: bounded playback prefetch, no total-duration limit."""
import tempfile
import threading


def tts_transport_parts(text, target=80):
    """Transport prefetch granularity, never a reply/content-length ceiling.

    Every character is retained, preferring the model's punctuation/word breaks.
    Small paid requests can finish promptly after a live interruption.
    """
    start = 0
    while start < len(text):
        end = min(start+target, len(text))
        if end < len(text):
            positions = [text.rfind(mark, start, end) for mark in '。！？!?；;，,、\n \t']
            boundary = max(positions)
            if boundary >= start:
                end = boundary+1
        yield text[start:end]
        start = end


class ReplyAudioSpool:
    def __init__(self):
        self.file = tempfile.TemporaryFile(mode='w+b', prefix='jarvis_voice_reply_')
        self.condition = threading.Condition()
        self.size = 0
        self.finished = self.success = self.closed = False

    def append(self, data):
        with self.condition:
            if self.finished or self.closed:
                raise ValueError('voice_audio_spool_closed')
            self.file.seek(self.size)
            if self.file.write(data) != len(data):
                raise OSError('voice_audio_spool_short_write')
            self.size += len(data)
            self.condition.notify_all()

    def finish(self, success):
        with self.condition:
            if not self.finished:
                self.finished, self.success = True, bool(success)
            self.condition.notify_all()

    def packets(self, stopped, packet_bytes=4800):
        offset = 0
        while not stopped():
            with self.condition:
                while offset == self.size and not self.finished and not stopped():
                    self.condition.wait(.05)
                if stopped():
                    return
                if offset == self.size and self.finished:
                    return
                self.file.seek(offset)
                data = self.file.read(min(packet_bytes, self.size-offset))
                offset += len(data)
            if data:
                yield data

    def close(self):
        with self.condition:
            if not self.closed:
                self.closed = True
                self.file.close()
