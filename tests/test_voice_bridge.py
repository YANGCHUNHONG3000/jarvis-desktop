"""Local voice boundaries; no audio hardware, ASR loading or speech playback."""
import io
import json
from pathlib import Path
import subprocess
import sys
import wave

import pytest

from agent_service import voice_bridge as voice


def wav_bytes(*, rate=16000, channels=1, width=2, frames=1600, silent=False):
    output = io.BytesIO()
    with wave.open(output, 'wb') as audio:
        audio.setnchannels(channels)
        audio.setsampwidth(width)
        audio.setframerate(rate)
        audio.writeframes((b'\x00' if silent else b'\x01') * frames * channels * width)
    return output.getvalue()


def test_wav_validation_returns_exact_bytes_and_facts(tmp_path):
    path = tmp_path / 'input.wav'
    path.write_bytes(wav_bytes())
    data, facts = voice.read_wav(path)
    assert data == path.read_bytes()
    assert facts['seconds'] == .1 and facts['sample_rate'] == 16000
    assert len(facts['sha256']) == 64


@pytest.mark.parametrize('kwargs', [{'rate': 22050}, {'channels': 2}, {'width': 1},
                                   {'frames': 0}, {'silent': True}, {'frames': 16000*31}])
def test_wrong_audio_is_rejected_before_asr(tmp_path, kwargs):
    path = tmp_path / 'input.wav'
    path.write_bytes(wav_bytes(**kwargs))
    with pytest.raises(voice.VoiceBridgeError):
        voice.read_wav(path)


def test_truncated_wav_cannot_be_recognized(tmp_path):
    path = tmp_path / 'input.wav'
    path.write_bytes(wav_bytes()[:-2])
    with pytest.raises(voice.VoiceBridgeError, match='truncated'):
        voice.read_wav(path)


def test_local_model_search_requires_complete_existing_files(tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, 'ASR_MODEL_DIR', str(tmp_path/'configured'))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    with pytest.raises(voice.VoiceBridgeError, match='model_missing'):
        voice.local_model_dir()
    model = tmp_path/'.cache/modelscope/models/iic--SenseVoiceSmall/snapshots/master'
    model.mkdir(parents=True)
    for name in voice.MODEL_FILES:
        (model/name).write_bytes(b'existing local fixture')
    assert voice.local_model_dir() == model.resolve()


@pytest.mark.parametrize('text,stops', [('停止。', True), (' 停止当前任务！ ', True),
                                      ('取消当前任务', True), ('停止显示公式', False),
                                      ('不要停止', False), ('stop', False)])
def test_stop_intent_is_exact_and_bounded(text, stops):
    assert voice.is_stop_text(text) is stops


class Process:
    def __init__(self, on_input=lambda _: None):
        self.returncode = None
        self.on_input = on_input
        self.terminated = self.killed = False
    def communicate(self, input=None, timeout=None):
        if input is not None:
            self.on_input(input)
        self.returncode = 0
        return None, None
    def poll(self):
        return self.returncode
    def terminate(self):
        self.terminated = True
        self.returncode = -1
    def kill(self):
        self.killed = True
        self.returncode = -1


def test_recognition_snapshots_input_and_removes_temporary_audio(tmp_path, monkeypatch):
    source = tmp_path/'my.wav'
    source.write_bytes(wav_bytes())
    original = source.read_bytes()
    seen = {}
    monkeypatch.setattr(voice, 'local_model_dir', lambda: tmp_path)
    def on_input(payload):
        request = json.loads(payload)
        frozen = Path(request['wav'])
        seen['temporary'] = frozen
        assert frozen.read_bytes() == original and frozen != source
        source.write_bytes(b'changed after snapshot')
        Path(request['result']).write_text(json.dumps({'ok': True, 'text': '测试指令'}), encoding='utf-8')
    commands = []
    def process(command):
        commands.append(command)
        return Process(on_input)
    monkeypatch.setattr(voice, '_process', process)
    result = voice.recognize(wav_path=source)
    assert result['text'] == '测试指令'
    assert not seen['temporary'].exists()
    assert commands == [[sys.executable, '-m', 'agent_service.voice_bridge', '--worker']]
    assert source.read_bytes() == b'changed after snapshot'


def test_cancellation_kills_owned_job_and_never_reads_late_result(tmp_path, monkeypatch):
    process = Process()
    with pytest.raises(voice.VoiceBridgeError, match='cancelled'):
        voice._communicate(process, b'{}', stop=lambda: True, timeout=10)
    assert process.terminated


def test_timeout_terminates_child_without_restarting(monkeypatch):
    process = Process()
    with pytest.raises(voice.VoiceBridgeError, match='timed_out'):
        voice._communicate(process, b'{}', stop=lambda: False, timeout=0)
    assert process.terminated


def test_cancel_after_completion_still_discards_result():
    calls = iter([False, True])
    with pytest.raises(voice.VoiceBridgeError, match='cancelled'):
        voice._communicate(Process(), b'{}', stop=lambda: next(calls), timeout=10)


def test_sapi_passes_text_as_json_not_script(monkeypatch):
    text = '测试 $() ` & <voice>" 文本'
    calls = []
    process = Process(lambda payload: calls.append(json.loads(payload)))
    monkeypatch.setattr(voice, '_process', lambda command: calls.append(command) or process)
    result = voice.speak_local(text)
    assert calls[1] == {'text': text, 'output': None}
    assert text not in calls[0][-1]
    assert 'Speak([string]$request.text, 16)' in calls[0][-1]
    assert result['played'] and result['provider'] == 'windows-sapi-local'


def test_sapi_never_overwrites_existing_audio(tmp_path, monkeypatch):
    path = tmp_path/'existing.wav'
    path.write_bytes(b'keep')
    monkeypatch.setattr(voice, '_process', lambda _: pytest.fail('must not start speech'))
    with pytest.raises(voice.VoiceBridgeError, match='output_exists'):
        voice.speak_local('测试', output_path=path)
    assert path.read_bytes() == b'keep'


def test_sapi_synthesis_is_silent_and_exclusively_publishes_checked_audio(tmp_path, monkeypatch):
    output = tmp_path/'new.wav'
    seen = []
    def synthesize(payload):
        request = json.loads(payload)
        temporary = Path(request['output'])
        seen.append(temporary)
        assert temporary != output
        temporary.write_bytes(wav_bytes())
    monkeypatch.setattr(voice, '_process', lambda _: Process(synthesize))
    result = voice.speak_local('合成而不播放', output_path=output)
    assert result['played'] is False and output.read_bytes() == wav_bytes()
    assert not seen[0].exists()


def test_sapi_does_not_overwrite_file_created_while_synthesizing(tmp_path, monkeypatch):
    output = tmp_path/'new.wav'
    def synthesize(payload):
        Path(json.loads(payload)['output']).write_bytes(wav_bytes())
        output.write_bytes(b'new user file')
    monkeypatch.setattr(voice, '_process', lambda _: Process(synthesize))
    with pytest.raises(FileExistsError):
        voice.speak_local('合成测试', output_path=output)
    assert output.read_bytes() == b'new user file'


def test_worker_socket_guard_blocks_network_without_parent_changes():
    code = ('from agent_service.voice_bridge import _offline_only; import socket; '
            '_offline_only(); socket.create_connection(("example.invalid",443))')
    result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
    assert result.returncode != 0 and 'voice_network_disabled' in result.stderr
