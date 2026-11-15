"""Voice panel consent, draft identity and cancellation, without real audio."""
import tkinter as tk

import pytest

from agent_service.instruction_draft import InstructionDraft
from agent_service import voice_bridge_panel as ui


class DeferredThread:
    pending = []
    def __init__(self, *, target, **_kwargs):
        self.target = target
    def start(self):
        self.pending.append(self.target)


@pytest.fixture(scope='module')
def hidden_root():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def panel(monkeypatch, hidden_root):
    root = hidden_root
    widget = tk.Text(root)
    draft = InstructionDraft(widget)
    stopped, changed = [], []
    p = ui.VoiceBridgePanel(root, draft=draft, stop_task=lambda: stopped.append(True),
                             on_draft_changed=lambda: changed.append(True),
                             get_status=lambda: '等待用户批准')
    p.window.withdraw()
    DeferredThread.pending = []
    monkeypatch.setattr(ui.threading, 'Thread', DeferredThread)
    yield p, draft, stopped, changed
    p.close()
    widget.destroy()


def finish(p):
    DeferredThread.pending.pop(0)()
    p.window.after_cancel(p.poll_id)
    p.poll()


def recognize(p, text='读取当前文档字数'):
    p.start('recognize', lambda _stop: {'text': text, 'microphone': False})
    finish(p)


def test_open_has_no_worker_audio_or_approval(panel):
    p, draft, stopped, changed = panel
    assert not p.running and not DeferredThread.pending
    assert draft.snapshot()['text'] == '' and not stopped and not changed
    assert str(p.adopt_button['state']) == 'disabled'


def test_recognition_previews_then_explicitly_adopts_only_draft(panel):
    p, draft, stopped, changed = panel
    recognize(p)
    assert p.preview.get('1.0', 'end-1c') == '读取当前文档字数'
    assert draft.snapshot()['text'] == '' and not changed and not stopped
    p.preview.replace('1.0', 'end-1c', '核对后修正的指令')
    assert p.adopt()
    assert draft.snapshot()['text'] == '核对后修正的指令'
    assert changed == [True] and stopped == []
    assert '尚未执行' in p.status.get()


@pytest.mark.parametrize('same_text', [False, True])
def test_new_draft_revision_cannot_be_overwritten_by_late_voice(panel, same_text):
    p, draft, _stopped, changed = panel
    draft.adopt('原草稿')
    p.start('recognize', lambda _stop: {'text': '迟到识别'})
    draft.adopt('新草稿')
    if same_text:
        draft.adopt('原草稿')
    ticket = draft.snapshot()
    finish(p)
    assert not p.adopt() and draft.unchanged(ticket) and not changed
    assert '保留新草稿' in p.status.get()


def test_cancel_discards_even_successful_late_worker(panel):
    p, draft, _stopped, _changed = panel
    p.start('recognize', lambda _stop: {'text': '不应采纳'})
    p.cancel()
    finish(p)
    assert not p.transcript_ready and not p.adopt()
    assert draft.snapshot()['text'] == '' and '已停止语音操作' in p.status.get()


def test_recording_requires_explicit_button_callback(panel, monkeypatch):
    p, _draft, _stopped, _changed = panel
    calls = []
    monkeypatch.setattr(ui.voice_bridge, 'recognize', lambda **kwargs:
                        calls.append(kwargs) or {'text': '用户主动录音', 'microphone': True})
    assert not calls
    p.record()
    assert not calls  # Deferred worker proves merely opening had no audio.
    finish(p)
    assert calls[0]['record_seconds'] == 5 and 'wav_path' not in calls[0]
    assert '麦克风录音' in p.status.get()


def test_busy_blocks_recording_but_stop_uses_original_callback(panel):
    p, _draft, stopped, _changed = panel
    p.busy = lambda: True
    p.record()
    assert not DeferredThread.pending
    p.request_task_stop()
    assert stopped == [True]


def test_recognized_stop_needs_explicit_confirmation_and_uses_original_cancel(panel):
    p, draft, stopped, changed = panel
    recognize(p, '停止当前任务。')
    assert stopped == []
    p.busy = lambda: True
    assert not p.adopt() and stopped == []
    assert '确认' in p.status.get()
    p.request_task_stop()
    assert stopped == [True]
    assert draft.snapshot()['text'] == '' and changed == []


def test_stop_substring_is_an_ordinary_instruction(panel):
    p, draft, stopped, _changed = panel
    recognize(p, '停止显示公式后读取表格')
    assert p.adopt() and stopped == []
    assert draft.snapshot()['text'] == '停止显示公式后读取表格'


def test_explicit_status_speech_uses_only_local_sapi(panel, monkeypatch):
    p, _draft, _stopped, _changed = panel
    calls = []
    monkeypatch.setattr(ui.voice_bridge, 'speak_local', lambda text, **kwargs:
                        calls.append((text, kwargs)) or {'ok': True})
    p.speak_status()
    assert calls == []
    finish(p)
    assert calls[0][0] == '等待用户批准' and 'stop' in calls[0][1]
    assert '本地播报完成' in p.status.get()


def test_close_cancels_worker_without_adopting_result(panel):
    p, draft, stopped, changed = panel
    p.start('recognize', lambda stop: {'text': '关闭后结果', 'stopped': stop()})
    p.close()
    DeferredThread.pending.pop(0)()
    assert p.stop_event.is_set() and draft.snapshot()['text'] == ''
    assert stopped == changed == []
