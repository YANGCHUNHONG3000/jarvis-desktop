"""Explicit desktop voice input, outside the frozen Runtime.

The only ASR backend is the already installed local SenseVoice model. Recording
is available only as an explicit job; importing this module never opens audio.
Audio lives in an OS temporary directory and is removed when the job finishes.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import wave

RATE = 16000
MAX_SECONDS = 30
MAX_WAV_BYTES = RATE * 2 * MAX_SECONDS + 65536
MAX_TEXT = 4000
MODEL_FILES = ('model.pt', 'config.yaml', 'am.mvn',
               'chn_jpn_yue_eng_ko_spectok.bpe.model')
STOP_TEXTS = frozenset(('停止', '停止当前任务', '取消当前任务'))


class VoiceBridgeError(ValueError):
    pass


def checked_text(text):
    if type(text) is not str or not 1 <= len(text.strip()) <= MAX_TEXT:
        raise VoiceBridgeError('voice_text_invalid')
    text = text.strip()
    if any(ord(c) < 32 and c not in '\n\t' for c in text):
        raise VoiceBridgeError('voice_text_invalid')
    return text


def is_stop_text(text):
    return checked_text(text).rstrip('。.!！?？').strip() in STOP_TEXTS


def local_model_dir():
    """Known configuration/cache locations only; never search or download."""
    from config import ASR_MODEL_DIR
    cache = Path.home() / '.cache/modelscope'
    candidates = [Path(ASR_MODEL_DIR),
                  cache / 'models/iic--SenseVoiceSmall/snapshots/master',
                  cache / 'models/SenseVoiceSmall/snapshots/master',
                  cache / 'hub/models/iic/SenseVoiceSmall',
                  cache / 'hub/iic/SenseVoiceSmall']
    for path in candidates:
        if all((path / name).is_file() for name in MODEL_FILES):
            return path.resolve()
    raise VoiceBridgeError('voice_local_model_missing')


def read_wav(path):
    """Bounded PCM16 mono WAV. Reject rather than silently changing audio."""
    path = Path(path)
    with path.open('rb') as stream:
        data = stream.read(MAX_WAV_BYTES + 1)
    if len(data) > MAX_WAV_BYTES:
        raise VoiceBridgeError('voice_wav_too_large')
    try:
        with wave.open(io.BytesIO(data), 'rb') as audio:
            frames = audio.getnframes()
            if (audio.getnchannels() != 1 or audio.getsampwidth() != 2
                    or audio.getframerate() != RATE or audio.getcomptype() != 'NONE'
                    or not 1 <= frames <= RATE * MAX_SECONDS):
                raise VoiceBridgeError('voice_wav_format_invalid')
            pcm = audio.readframes(frames)
            if len(pcm) != frames * 2 or not any(pcm):
                raise VoiceBridgeError('voice_wav_empty_or_truncated')
    except (wave.Error, EOFError) as exc:
        raise VoiceBridgeError('voice_wav_invalid') from exc
    return data, {'sha256': hashlib.sha256(data).hexdigest(),
                  'seconds': frames / RATE, 'sample_rate': RATE}


def _offline_only():
    """Child-process guard: a cache miss cannot turn into a download/API call."""
    import socket
    def denied(*_args, **_kwargs):
        raise VoiceBridgeError('voice_network_disabled')
    socket.socket.connect = denied
    socket.socket.connect_ex = denied
    socket.create_connection = denied
    socket.getaddrinfo = denied
    os.environ.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1',
                      MODELSCOPE_OFFLINE='1')


def _transcribe(path):
    data, facts = read_wav(path)
    model_dir = local_model_dir()
    # Reuse the frozen engine's WAV/text normalization, with a separate local
    # instance and an explicit directory instead of its provider-name loader.
    from asr.sensevoice import SenseVoiceEngine
    from funasr import AutoModel
    class DesktopLocalEngine(SenseVoiceEngine):
        _instance = None
    engine = DesktopLocalEngine()
    load_started = time.monotonic()
    engine._model = AutoModel(model=str(model_dir), device='cpu',
                              disable_update=True, trust_remote_code=False,
                              disable_pbar=True)
    model_load_seconds = time.monotonic() - load_started
    transcribe_started = time.monotonic()
    text = checked_text(engine.transcribe(data))
    return {'text': text, 'audio': facts, 'provider': 'local-sensevoice',
            'model_dir': str(model_dir), 'microphone': False, 'device': 'cpu',
            'model_load_seconds': model_load_seconds,
            'transcribe_seconds': time.monotonic() - transcribe_started}


def _record(path, seconds):
    if type(seconds) is not int or not 1 <= seconds <= 10:
        raise VoiceBridgeError('voice_record_duration_invalid')
    local_model_dir()  # Refuse before opening a microphone if ASR is unavailable.
    import sounddevice as sd
    recording = sd.rec(seconds * RATE, samplerate=RATE, channels=1, dtype='int16')
    try:
        sd.wait()
    finally:
        sd.stop()
    with wave.open(str(path), 'wb') as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(RATE)
        audio.writeframes(recording.tobytes())


def _communicate(process, payload, *, stop, timeout):
    deadline = time.monotonic() + timeout
    pending = payload
    try:
        while True:
            if stop():
                raise VoiceBridgeError('voice_cancelled')
            if time.monotonic() >= deadline:
                raise VoiceBridgeError('voice_timed_out')
            try:
                process.communicate(input=pending, timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                pending = None
        if stop():
            raise VoiceBridgeError('voice_cancelled')
        if process.returncode:
            raise VoiceBridgeError('voice_process_failed')
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()


def _process(command):
    options = {'stdin': subprocess.PIPE, 'stdout': subprocess.DEVNULL,
               'stderr': subprocess.DEVNULL,
               'cwd': str(Path(__file__).resolve().parents[1])}
    if os.name == 'nt':
        options['creationflags'] = subprocess.CREATE_NO_WINDOW
    return subprocess.Popen(command, **options)


def recognize(*, wav_path=None, record_seconds=None, stop=lambda: False, timeout=180):
    """Run one explicit, cancellable local job. Never called on panel open."""
    if (wav_path is None) == (record_seconds is None):
        raise VoiceBridgeError('voice_input_invalid')
    if stop():
        raise VoiceBridgeError('voice_cancelled')
    local_model_dir()
    with tempfile.TemporaryDirectory(prefix='jarvis-desktop-voice-') as folder:
        job = Path(folder)
        wav = job / 'input.wav'
        if wav_path is not None:
            data, _facts = read_wav(wav_path)
            wav.write_bytes(data)
        elif type(record_seconds) is not int or not 1 <= record_seconds <= 10:
            raise VoiceBridgeError('voice_record_duration_invalid')
        result_path = job / 'result.json'
        request = {'wav': str(wav), 'result': str(result_path),
                   'record_seconds': record_seconds}
        process = _process([sys.executable, '-m', 'agent_service.voice_bridge', '--worker'])
        _communicate(process, json.dumps(request).encode('utf-8'), stop=stop, timeout=timeout)
        if not result_path.is_file() or result_path.stat().st_size > 65536:
            raise VoiceBridgeError('voice_result_missing')
        result = json.loads(result_path.read_text(encoding='utf-8'))
        if result.get('ok') is not True:
            error = VoiceBridgeError(result.get('code', 'voice_recognition_failed'))
            error.diagnostic = result.get('diagnostic', '')
            raise error
        result['text'] = checked_text(result['text'])
        return result


_SAPI_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
$request = [Console]::In.ReadToEnd() | ConvertFrom-Json
$voice = New-Object -ComObject SAPI.SpVoice
$voices = $voice.GetVoices()
$selected = $null
for ($i=0; $i -lt $voices.Count; $i++) {
  $token = $voices.Item($i)
  if ($token.GetAttribute('Language') -match '(?i)(^|;)804($|;)') { $selected = $token; break }
}
if ($null -eq $selected) { throw 'voice_local_chinese_voice_missing' }
$voice.Voice = $selected
$stream = $null
try {
  if ($request.output) {
    $stream = New-Object -ComObject SAPI.SpFileStream
    $stream.Format.Type = 18
    $stream.Open([string]$request.output, 3, $false)
    $voice.AudioOutputStream = $stream
  }
  [void]$voice.Speak([string]$request.text, 16)
} finally {
  if ($null -ne $stream) { $stream.Close() }
}
'''


def speak_local(text, *, stop=lambda: False, timeout=90, output_path=None):
    """Explicit local Chinese SAPI speech; output_path synthesizes without playback."""
    text = checked_text(text)
    if os.name != 'nt':
        raise VoiceBridgeError('voice_sapi_windows_only')
    if stop():
        raise VoiceBridgeError('voice_cancelled')
    output = None
    if output_path is not None:
        output = Path(output_path).resolve()
        if output.exists():
            raise VoiceBridgeError('voice_output_exists')
        if not output.parent.is_dir():
            raise VoiceBridgeError('voice_output_parent_missing')
    powershell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    with tempfile.TemporaryDirectory(prefix='jarvis-desktop-sapi-') as folder:
        temporary = Path(folder) / 'speech.wav' if output else None
        process = _process([str(powershell), '-NoProfile', '-NonInteractive', '-Command', _SAPI_SCRIPT])
        payload = json.dumps({'text': text, 'output': str(temporary) if temporary else None},
                             ensure_ascii=True).encode('ascii')
        _communicate(process, payload, stop=stop, timeout=timeout)
        if output:
            data, facts = read_wav(temporary)
            # Exclusive creation also protects a file appearing during synthesis.
            with output.open('xb') as stream:
                stream.write(data)
            return {'ok': True, 'provider': 'windows-sapi-local', 'audio': facts,
                    'output': str(output), 'played': False}
    return {'ok': True, 'provider': 'windows-sapi-local', 'played': True}


def _worker_main():
    request = json.loads(sys.stdin.buffer.read(65537))
    result_path = Path(request['result'])
    try:
        _offline_only()
        wav = Path(request['wav'])
        seconds = request.get('record_seconds')
        if seconds is not None:
            _record(wav, seconds)
        result = _transcribe(wav)
        result.update(ok=True, microphone=seconds is not None)
    except Exception as exc:
        result = {'ok': False, 'code': str(exc) if isinstance(exc, VoiceBridgeError)
                  else 'voice_recognition_failed',
                  'diagnostic': type(exc).__name__ + ': ' + str(exc)[:500]}
    result_path.write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')


if __name__ == '__main__':
    if sys.argv[1:] == ['--worker']:
        _worker_main()
    else:
        raise SystemExit('Internal local voice worker; use the desktop voice panel.')
