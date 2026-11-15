"""Thin explicit voice-to-draft UI. It owns no task execution or approval."""
import queue
import threading
import tkinter as tk
from tkinter import filedialog, ttk

from . import voice_bridge


ERRORS = {
    'voice_cancelled': '已停止语音操作；未带入任务草稿。',
    'voice_timed_out': '本地语音操作超时；未带入任务草稿。',
    'voice_local_model_missing': '未找到完整的本地 SenseVoice 模型；不会下载或调用云端识别。',
    'voice_wav_format_invalid': '录音需为 16kHz、16位、单声道 PCM WAV，最长30秒。',
    'voice_wav_empty_or_truncated': '录音为空、全静音或不完整；请重新选择。',
    'voice_wav_too_large': '录音超过大小限制；请选择最长30秒的PCM WAV。',
    'voice_wav_invalid': '无法读取此WAV录音。',
    'voice_text_invalid': '未识别到有效文字；请重新录音或选择文件。',
    'voice_network_disabled': '本地识别尝试联网，已阻止；不会转用云端。',
    'voice_process_failed': '本地语音进程未完成；未带入任务草稿。',
    'voice_recognition_failed': '本地识别未完成；未带入任务草稿。',
}


class VoiceBridgePanel:
    def __init__(self, root, *, draft, on_draft_changed=lambda: None,
                 busy=lambda: False, stop_task=lambda: None, get_status=lambda: ''):
        self.draft = draft
        self.on_draft_changed = on_draft_changed
        self.busy = busy
        self.stop_task = stop_task
        self.get_status = get_status
        self.window = tk.Toplevel(root)
        self.window.title('语音输入与本地播报')
        self.window.geometry('740x460')
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        self.closed = self.running = False
        self.stop_event = threading.Event()
        self.messages = queue.Queue()
        self.generation = 0
        self.draft_ticket = None
        self.transcript_ready = False
        self.status = tk.StringVar(value='等待主动操作。打开此窗口不会开麦、播音或联网。')
        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='本地识别后先核对文字，再带入“交给贾维斯”的任务草稿。'
                  '原有规划、预览和批准仍需逐步操作。', wraplength=700).pack(anchor='w')
        row = ttk.Frame(frame)
        row.pack(fill='x', pady=8)
        self.import_button = ttk.Button(row, text='导入已有WAV并识别…', command=self.import_wav)
        self.import_button.pack(side='left')
        self.record_button = ttk.Button(row, text='录音5秒并识别', command=self.record)
        self.record_button.pack(side='left', padx=6)
        self.cancel_button = ttk.Button(row, text='停止语音操作', command=self.cancel, state='disabled')
        self.cancel_button.pack(side='left')
        ttk.Label(frame, text='只有点击“录音5秒并识别”才使用默认麦克风；录音仅存系统临时目录，'
                  '结束后清除。也可导入16kHz/16位/单声道PCM WAV（最长30秒）。',
                  wraplength=700).pack(anchor='w')
        self.preview = tk.Text(frame, height=9, wrap='word')
        self.preview.pack(fill='both', expand=True, pady=8)
        row = ttk.Frame(frame)
        row.pack(fill='x')
        self.adopt_button = ttk.Button(row, text='带入任务草稿（不执行）', command=self.adopt, state='disabled')
        self.adopt_button.pack(side='left')
        self.speak_button = ttk.Button(row, text='朗读识别文字', command=self.speak_preview, state='disabled')
        self.speak_button.pack(side='left', padx=6)
        self.status_button = ttk.Button(row, text='朗读当前任务状态', command=self.speak_status)
        self.status_button.pack(side='left')
        ttk.Button(frame, text='停止当前任务（使用原有取消）', command=self.request_task_stop).pack(anchor='w', pady=7)
        ttk.Label(frame, textvariable=self.status, wraplength=700).pack(anchor='w')
        self.poll_id = self.window.after(100, self.poll)

    def _controls(self):
        state = 'disabled' if self.running else 'normal'
        self.import_button.configure(state=state)
        self.record_button.configure(state=state)
        self.status_button.configure(state=state)
        self.cancel_button.configure(state='normal' if self.running else 'disabled')
        ready = not self.running and self.transcript_ready
        self.adopt_button.configure(state='normal' if ready else 'disabled')
        self.speak_button.configure(state='normal' if ready else 'disabled')

    def start(self, kind, work):
        if self.closed or self.running:
            return False
        if self.busy():
            self.status.set('当前任务仍在运行；请先停止或等待，再使用语音输入/播报。')
            return False
        self.stop_event = threading.Event()
        stopped = self.stop_event
        self.running = True
        self.generation += 1
        generation = self.generation
        if kind == 'recognize':
            self.draft_ticket = self.draft.snapshot()
            self.transcript_ready = False
        self._controls()
        def worker():
            try:
                result = work(stopped.is_set)
                self.messages.put((generation, kind, result, None))
            except Exception as exc:
                code = str(exc) if isinstance(exc, voice_bridge.VoiceBridgeError) else 'voice_recognition_failed'
                self.messages.put((generation, kind, None, code))
        try:
            threading.Thread(target=worker, daemon=True, name='jarvis-desktop-voice').start()
        except RuntimeError:
            self.running = False
            self._controls()
            self.status.set('无法启动本地语音操作。')
            return False
        return True

    def import_wav(self):
        if self.closed or self.running or self.busy():
            return
        path = filedialog.askopenfilename(parent=self.window, title='选择已有录音',
                                          filetypes=[('PCM WAV录音', '*.wav')])
        if path and self.start('recognize', lambda stop: voice_bridge.recognize(wav_path=path, stop=stop)):
            self.status.set('正在本地识别已有录音；不会联网。可点“停止语音操作”。')

    def record(self):
        if self.start('recognize', lambda stop: voice_bridge.recognize(record_seconds=5, stop=stop)):
            self.status.set('已请求录音5秒，然后在本地识别；可随时停止。')

    def cancel(self):
        if not self.running:
            return
        self.stop_event.set()
        self.transcript_ready = False
        self.status.set('正在停止语音操作；迟到的识别结果不会带入草稿。')
        self._controls()

    def poll(self):
        if self.closed:
            return
        try:
            while True:
                generation, kind, result, error = self.messages.get_nowait()
                if generation != self.generation or not self.running:
                    continue
                self.running = False
                if self.stop_event.is_set():
                    error = 'voice_cancelled'
                if error:
                    self.status.set(ERRORS.get(error, '本地语音操作未完成；未带入任务草稿。'))
                elif kind == 'recognize':
                    text = voice_bridge.checked_text(result['text'])
                    self.preview.replace('1.0', 'end-1c', text)
                    self.transcript_ready = True
                    source = '麦克风录音' if result.get('microphone') else '已有WAV录音'
                    self.status.set(source + '已本地识别。请核对文字；带入草稿后仍需原有预览/批准。')
                else:
                    self.status.set('本地播报完成。')
                self._controls()
        except queue.Empty:
            pass
        self.poll_id = self.window.after(100, self.poll)

    def adopt(self):
        if self.closed or self.running or not self.transcript_ready:
            return False
        try:
            text = voice_bridge.checked_text(self.preview.get('1.0', 'end-1c'))
        except voice_bridge.VoiceBridgeError:
            self.status.set(ERRORS['voice_text_invalid'])
            return False
        if voice_bridge.is_stop_text(text):
            self.status.set('识别为停止指令。请点击“停止当前任务（使用原有取消）”确认；草稿未更改。')
            return False
        if self.busy():
            self.status.set('当前任务仍在运行；不会更改任务草稿。')
            return False
        if not self.draft.unchanged(self.draft_ticket):
            self.status.set('任务草稿已变化，已保留新草稿。请重新导入/录音后核对。')
            return False
        self.draft.adopt(text)
        self.on_draft_changed()
        self.transcript_ready = False
        self._controls()
        self.status.set('已带入任务草稿，尚未执行。请回主界面按原有流程规划并批准。')
        return True

    def request_task_stop(self):
        if self.closed:
            return
        self.stop_task()
        self.status.set('已转交原有停止入口；实际停止状态以当前任务回执为准。')

    def speak_preview(self):
        if not self.transcript_ready:
            return
        self._speak(self.preview.get('1.0', 'end-1c'))

    def speak_status(self):
        self._speak(self.get_status())

    def _speak(self, text):
        try:
            text = voice_bridge.checked_text(text)
        except voice_bridge.VoiceBridgeError:
            self.status.set('没有可播报的文字。')
            return
        if self.start('speak', lambda stop: voice_bridge.speak_local(text, stop=stop)):
            self.status.set('正在使用系统本地中文语音播报；可点“停止语音操作”。')

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.stop_event.set()
        self.generation += 1
        try:
            self.window.after_cancel(self.poll_id)
            self.window.destroy()
        except tk.TclError:
            pass
