"""Per-submission scope choices; no persisted permissions or tool execution."""
from copy import deepcopy
import re
import tkinter as tk
from tkinter import ttk


class NativeScopeControls:
    def __init__(self, parent, *, draft, refresh):
        self.draft = draft
        self.available = []
        self.frame = ttk.LabelFrame(parent, text='下一次提交的范围（不随成果保留）', padding=6)
        self.frame.pack(fill='x', pady=5)
        line = ttk.Frame(self.frame)
        line.pack(fill='x')
        ttk.Label(line, text='公开网站：').pack(side='left')
        self.sites = tk.StringVar()
        self.site_entry = ttk.Entry(line, textvariable=self.sites)
        self.site_entry.pack(side='left', fill='x', expand=True)
        self.infer_button = ttk.Button(line, text='从指令识别网站', command=self.infer_sites)
        self.infer_button.pack(side='left', padx=4)
        self.refresh_button = ttk.Button(line, text='刷新窗口', command=refresh)
        self.refresh_button.pack(side='left')
        self.windows = tk.Listbox(self.frame, height=2, selectmode='multiple', exportselection=False)
        self.windows.pack(fill='x', pady=4)
        self.web_interaction = tk.BooleanVar(value=False)
        self.web_option = ttk.Checkbutton(self.frame, variable=self.web_interaction,
            text='允许本次公开站内搜索和结果链接（仅任务原文中的搜索词）')
        self.web_option.pack(anchor='w')
        self.applied = tk.StringVar(value='网站留空、窗口不选：仅处理文件。网页只读；窗口仅执行已有可核验操作。')
        ttk.Label(self.frame, textvariable=self.applied, wraplength=750).pack(anchor='w')

    def infer_sites(self):
        text = self.draft.snapshot()['text']
        urls = re.findall(r'https://[^\s<>\"\'，。；、（）【】]+', text)
        self.sites.set(' '.join(dict.fromkeys(url.rstrip('.,;:!?)）') for url in urls)))

    def set_windows(self, windows):
        self.available = deepcopy(windows)
        state = self.windows['state']
        self.windows.configure(state='normal')
        try:
            self.windows.delete(0, 'end')
            for i, window in enumerate(windows, 1):
                app = '资源管理器' if window.get('profile') == 'explorer' else 'WPS'
                self.windows.insert('end', f'{i}. {window.get("title", "未命名窗口")}（{app}）')
        finally:
            self.windows.configure(state=state)
        self.applied.set('选择本次允许操作的窗口（最多两个）；重新打开或切换文档后请刷新。')

    def selection(self):
        indexes = self.windows.curselection()
        if len(indexes) > 2:
            raise ValueError('native_task_max_two_windows')
        choice = {'sites': self.sites.get().strip(),
                  'windows': [deepcopy(self.available[i]) for i in indexes]}
        if self.web_interaction.get():
            if not choice['sites'] or choice['windows']:
                raise ValueError('native_web_requires_sites_only')
            choice['web_interaction'] = True
        return choice

    def submitted(self, choice):
        sites = choice['sites'] or '无'
        windows = '、'.join(w.get('title', '未命名窗口') for w in choice['windows']) or '无'
        extra = '；允许公开站内搜索及结果链接' if choice.get('web_interaction') else ''
        self.applied.set('本次已提交：网站 ' + sites + '；窗口 ' + windows + extra + '。后续任务范围已清空。')
        self.sites.set('')
        self.web_interaction.set(False)
        state = self.windows['state']
        self.windows.configure(state='normal')
        try:
            self.windows.selection_clear(0, 'end')
        finally:
            self.windows.configure(state=state)

    def controls(self, ready):
        state = 'normal' if ready else 'disabled'
        for widget in (self.site_entry, self.infer_button, self.refresh_button, self.windows, self.web_option):
            widget.configure(state=state)
