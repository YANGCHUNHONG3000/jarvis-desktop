"""Local WorkBuddy trial UI. Opening/restoring never submits a task."""
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import tkinter as tk
from tkinter import filedialog, ttk

from .workbuddy_bridge import WorkBuddyStore, OpenAPI
from .workbuddy_desktop import desktop_executable

LABELS = {'prepared': '已准备，尚未投递',
          'awaiting_verified_result': '交接已准备或发送状态未知；请核对原会话，不要重复发送',
          'submitted': 'API 已接收，结果待核验',
          'submitted_desktop': 'WorkBuddy 界面已确认接收，等待成果',
          'verified_result': '成果校验通过，等待收回', 'collected': '成果已核验收回'}


class WorkBuddyPanel:
    def __init__(self, parent, instruction='', *, store=None, task_id=None):
        self.store = store or WorkBuddyStore()
        self.window = tk.Toplevel(parent)
        self.window.title('Jarvis · WorkBuddy 外包试验')
        self.window.geometry('850x680')
        self.task_id, self.inputs = task_id, []
        self.last_display = None
        self.inbox = queue.Queue()
        self.busy = False
        self.stop_event = threading.Event()
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='WorkBuddy 外包试验', font=('', 14)).pack(anchor='w')
        ttk.Label(frame, text='自动投递会占用 WorkBuddy 界面、鼠标和剪贴板；请先结束输入。'
                  'WorkBuddy 需已登录并运行。', wraplength=810).pack(anchor='w', pady=4)
        ttk.Label(frame, text='WorkBuddy 使用其自身权限；首轮仅选测试资料副本。'
                  '关闭本窗口只停止本地观察，不能保证停止 WorkBuddy。', wraplength=810).pack(anchor='w')
        self.text = tk.Text(frame, height=6, wrap='word')
        self.text.insert('1.0', instruction)
        self.text.pack(fill='x', pady=8)
        row = ttk.Frame(frame)
        row.pack(fill='x')
        ttk.Button(row, text='选择测试资料…', command=self.choose).pack(side='left')
        self.input_label = tk.StringVar(value='未选资料（仅支持 UTF-8 文本、CSV、JSON、Markdown）')
        ttk.Label(frame, textvariable=self.input_label, wraplength=810).pack(anchor='w')
        buttons = ttk.Frame(frame)
        buttons.pack(fill='x', pady=8)
        ttk.Button(buttons, text='准备新任务', command=self.prepare).pack(side='left')
        ttk.Button(buttons, text='自动投递到 WorkBuddy', command=self.automatic).pack(side='left', padx=5)
        ttk.Button(buttons, text='复制任务并打开 WorkBuddy', command=self.desktop).pack(side='left', padx=5)
        ttk.Button(buttons, text='通过已授权 API 发送', command=self.api).pack(side='left')
        ttk.Button(buttons, text='核验并收回成果', command=self.collect).pack(side='left', padx=5)
        self.status = tk.StringVar(value='等待准备。此窗口不会自动发送或重试任务。')
        ttk.Label(frame, textvariable=self.status, wraplength=810).pack(anchor='w')
        self.history = ttk.Combobox(frame, state='readonly')
        self.history.pack(fill='x', pady=8)
        self.history.bind('<<ComboboxSelected>>', self.restore)
        self.detail = tk.Text(frame, height=13, wrap='word', state='disabled')
        self.detail.pack(fill='both', expand=True)
        self.refresh_history()
        if task_id:
            self.restore_task()
        self.timer = self.window.after(1000, self.poll)

    def show_error(self, exc):
        # Do not display provider response bodies or credential-bearing errors.
        code = str(exc)
        self.status.set(code if re.fullmatch(r'workbuddy_[a-z0-9_]+', code) else
                        '操作未完成；请保留原任务，不要重复投递。')

    def choose(self):
        if self.busy:
            return
        selected = filedialog.askopenfilenames(parent=self.window,
                    filetypes=[('测试文本资料', '*.txt *.md *.csv *.json')])
        if selected:
            self.inputs = list(selected)
            self.input_label.set('；'.join(self.inputs))

    def prepare(self):
        if self.busy:
            return
        try:
            state = self.store.prepare(self.text.get('1.0', 'end-1c'), self.inputs)
            self.task_id = state['id']
            self.refresh_history()
            self.refresh()
        except Exception as exc:
            self.show_error(exc)

    def automatic(self):
        if not self.task_id or self.busy:
            return
        task_id = self.task_id
        self.busy = True
        self.stop_event.clear()
        self.status.set('正在新建 WorkBuddy 任务并自动投递；请暂勿操作鼠标键盘。')
        def run():
            try:
                self.store.dispatch_desktop(task_id, stop_event=self.stop_event)
                self.inbox.put(None)
            except Exception as exc:
                self.inbox.put(exc)
        threading.Thread(target=run, daemon=True, name='jarvis-workbuddy-ui').start()

    def desktop(self):
        if not self.task_id or self.busy:
            return
        try:
            executable = desktop_executable()
            if executable is None:
                selected = filedialog.askopenfilename(parent=self.window, title='选择已安装的 WorkBuddy.exe',
                                                      filetypes=[('WorkBuddy', 'WorkBuddy.exe')])
                if not selected:
                    return
                executable = Path(selected)
            if executable.name.lower() != 'workbuddy.exe' or not executable.is_file():
                raise ValueError('workbuddy_executable_invalid')
            state = self.store.inspect(self.task_id)
            if state['status'] != 'prepared':
                self.status.set('此任务已有交接记录；请在原会话核对，不能再次投递。')
                return
            message = self.store.stage_desktop(self.task_id)
            self.window.clipboard_clear()
            self.window.clipboard_append(message)
            self.window.update_idletasks()
            subprocess.Popen([str(executable)], creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            self.refresh()
            self.status.set('任务已复制；在 WorkBuddy 新任务中粘贴并发送一次。成果完成后会自动收回。')
        except Exception as exc:
            self.show_error(exc)

    def api(self):
        if not self.task_id or self.busy:
            return
        try:
            client = OpenAPI()
        except Exception as exc:
            self.show_error(exc)
            return
        task_id = self.task_id
        self.busy = True
        self.status.set('正在向已授权的 WorkBuddy 本地助理投递…')
        def run():
            try:
                self.store.dispatch(task_id, client)
                self.inbox.put(None)
            except Exception as exc:
                self.inbox.put(exc)
        threading.Thread(target=run, daemon=True).start()

    def refresh_history(self):
        self.history['values'] = sorted((p.name for p in self.store.base.glob('*')
                                       if p.is_dir() and re.fullmatch('[0-9a-f]{32}', p.name)), reverse=True)
        if self.task_id:
            self.history.set(self.task_id)

    def restore(self, _event=None):
        if self.busy:
            self.history.set(self.task_id or '')
            return
        self.task_id = self.history.get()
        self.restore_task()

    def restore_task(self):
        try:
            _, _, request = self.store.request(self.task_id)
            self.text.delete('1.0', 'end')
            self.text.insert('1.0', request['instruction'])
            self.inputs = []  # Restoring a task does not authorize original inputs for another task.
            self.input_label.set('原任务已绑定输入副本：' + '；'.join(i['path'] for i in request['inputs'])
                                 + '。新任务请重新选择资料。')
            self.refresh()
        except Exception as exc:
            self.show_error(exc)

    def refresh(self):
        state = self.store.inspect(self.task_id)
        if state == self.last_display:
            return state
        self.last_display = state
        self.status.set(LABELS[state['status']])
        body = f"任务：{state['id']}\n目录：{state['root']}\n要求：{state['instruction']}\n"
        if state['status'] == 'collected':
            body += '\n已收回本地成果：\n'
            for item in state['artifacts']:
                path = Path(state['root']) / 'collected' / Path(item['path']).name
                body += f'\n{path}\nSHA256 {item["sha256"]}\n'
        self.detail.configure(state='normal')
        self.detail.delete('1.0', 'end')
        self.detail.insert('1.0', body)
        self.detail.configure(state='disabled')
        return state

    def collect(self):
        if not self.task_id or self.busy:
            return
        try:
            self.store.collect(self.task_id)
            self.refresh()
        except Exception as exc:
            self.show_error(exc)

    def poll(self):
        try:
            result = self.inbox.get_nowait()
            self.busy = False
            if result:
                self.show_error(result)
        except queue.Empty:
            pass
        if self.task_id and not self.busy:
            try:
                state = self.store.inspect(self.task_id)
                if state['status'] == 'verified_result':
                    self.store.collect(self.task_id)
                self.refresh()
            except Exception as exc:
                self.show_error(exc)
        self.timer = self.window.after(1500, self.poll)

    def close(self):
        self.stop_event.set()
        self.window.after_cancel(self.timer)
        self.window.destroy()


def open_panel(parent, instruction=''):
    return WorkBuddyPanel(parent, instruction)
