"""User-operated local memory manager; original audio session must be stopped."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import uuid

from .voice_memory import VoiceMemory
from .voice_time import BEIJING

SOURCE_LABELS={'voice':'语音对话','manual':'手动提问','proactive_assistant':'主动联系',
    'legacy_microphone':'早期语音对话','legacy_explicit_memory':'早期明确记录',
    'user_memory_correction':'用户更正','validation_fixture':'测试记录'}
STATE_LABELS={'original':'原文有效','exclude':'已停用','correct':'采用更正'}


def display_time(value):
    try:
        when=datetime.fromisoformat(value)
        if when.tzinfo is None:return value+'（未标时区）'
        return when.astimezone(BEIJING).strftime('%Y-%m-%d %H:%M')
    except (ValueError,TypeError):return str(value)


class MemoryPanel:
    def __init__(self, parent, *, directory=None, on_close=lambda:None):
        import tkinter as tk
        from tkinter import ttk
        self.window=tk.Toplevel(parent);self.window.title('贾维斯 · 查看 / 管理记忆')
        self.window.geometry('1100x760');self.window.minsize(740,560)
        self.window.transient(parent);self.window.grab_set()
        self.on_close=on_close;self.memory=None;self.closing=False;self.future=None
        self.executor=ThreadPoolExecutor(max_workers=1,thread_name_prefix='VoiceMemoryManager')
        self.directory=directory;self.items={};self.next_before=None;self.selection=None
        self.health_warning=''
        frame=ttk.Frame(self.window,padding=16);frame.pack(fill='both',expand=True)
        ttk.Label(frame,text='管理期间已停止聊天与收音。更正和停用会跨重启保留，原始记录仍可查看。',
                  wraplength=1010).pack(anchor='w')
        ttk.Label(frame,text='操作仅作用于所选记录；其他重复提及仍可能被检索。可先搜索相关原话逐条核对。',
                  wraplength=1010).pack(anchor='w',pady=(3,10))
        search=ttk.Frame(frame);search.pack(fill='x')
        self.query=tk.StringVar();entry=ttk.Entry(search,textvariable=self.query);entry.pack(side='left',fill='x',expand=True)
        entry.bind('<Return>',lambda event:self.refresh())
        self.buttons=[]
        def button(parent,text,command):
            item=ttk.Button(parent,text=text,command=command);item.pack(side='left',padx=4)
            self.buttons.append(item);return item
        button(search,'搜索 / 刷新',self.refresh)
        button(search,'更早的记录',lambda:self.refresh(self.next_before) if self.next_before else None)
        columns=('time','source','state','content')
        listing=ttk.Frame(frame);listing.pack(fill='both',expand=True,pady=10)
        self.tree=ttk.Treeview(listing,columns=columns,show='headings',height=10,selectmode='browse')
        for key,title,width in [('time','记录时间（北京时间）',180),('source','来源',160),('state','采用状态',85),('content','用户内容',540)]:
            self.tree.heading(key,text=title);self.tree.column(key,width=width,stretch=key=='content')
        scrolling=ttk.Scrollbar(listing,orient='vertical',command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrolling.set)
        scrolling.pack(side='right',fill='y');self.tree.pack(side='left',fill='both',expand=True)
        self.tree.bind('<<TreeviewSelect>>',self.show_selected)
        self.details=tk.Text(frame,height=7,wrap='word',state='disabled');self.details.pack(fill='both',expand=True)
        ttk.Label(frame,text='更正为（填写当前应采用的信息，不会冒充原来的语音或助手回复）：').pack(anchor='w',pady=(10,3))
        self.correction=tk.Text(frame,height=3,wrap='word');self.correction.pack(fill='x')
        actions=ttk.Frame(frame);actions.pack(fill='x',pady=10)
        button(actions,'采用更正',lambda:self.change('correct'))
        button(actions,'停用所选记录',lambda:self.change('exclude'))
        button(actions,'重新采用原文',lambda:self.change('original'))
        button(actions,'导出全部记忆…',self.export)
        self.status=tk.StringVar(value='正在打开本地记忆，未调用云端。')
        ttk.Label(frame,textvariable=self.status,wraplength=1020).pack(anchor='w')
        ttk.Button(frame,text='返回聊天（保持停止）',command=self.close).pack(anchor='e',pady=(8,0))
        self.window.protocol('WM_DELETE_WINDOW',self.close)
        self.submit(self.open_memory,lambda unused:self.refresh())
        self.window.after(75,self.poll)

    def open_memory(self):
        self.memory=VoiceMemory(self.directory,import_legacy=False)

    def submit(self,operation,success):
        if self.future is not None or self.closing:return
        for button in self.buttons:button.configure(state='disabled')
        self.future=self.executor.submit(operation);self.success=success

    def poll(self):
        if self.future is not None and self.future.done():
            future=self.future;success=self.success;self.future=None
            for button in self.buttons:button.configure(state='normal')
            try:result=future.result()
            except Exception as exc:self.status.set('未完成：'+str(exc)+'。请刷新核对已保存状态；不会自动重做。')
            else:
                if not self.closing:success(result)
        if self.closing and self.future is None:
            if self.memory is not None:
                memory=self.memory;self.memory=None
                self.future=self.executor.submit(memory.close);self.success=lambda unused:None
            else:
                self.executor.shutdown(wait=False);self.window.destroy();self.on_close();return
        self.window.after(75,self.poll)

    def refresh(self,before=None):
        if self.memory is None:
            self.submit(self.open_memory,lambda unused:self.refresh());return
        query=self.query.get()
        self.submit(lambda:self.memory.request('browse',query=query,before=before),self.loaded)

    def loaded(self,value):
        previous=str(self.selection['seq']) if self.selection is not None else None
        self.selection=None;self.items={str(x['seq']):x for x in value['items']};self.next_before=value['next_before']
        self.tree.delete(*self.tree.get_children())
        for key,item in self.items.items():
            label=STATE_LABELS[item['action']]
            text=item['correction'] if item['action']=='correct' else item['original_user']
            self.tree.insert('', 'end', iid=key,values=(display_time(item['recorded_at']),SOURCE_LABELS.get(item['source'],'历史记录'),label,(text or '（助手主动联系）').replace('\n',' ')[:150]))
        self.details.configure(state='normal');self.details.delete('1.0','end');self.details.configure(state='disabled')
        self.correction.delete('1.0','end')
        if previous in self.items:
            self.tree.selection_set(previous);self.show_selected()
        self.status.set(f"共{value['total_records']}条，当前显示{len(self.items)}条。停用保留原件，不等于物理删除。"+self.health_warning)

    def show_selected(self,event=None):
        selected=self.tree.selection()
        if not selected:return
        self.selection=self.items[selected[0]];item=self.selection
        text=(f"来源：{SOURCE_LABELS.get(item['source'],'历史记录')}\n记录时间（北京时间）：{display_time(item['recorded_at'])}\n"
              f"原用户内容：{item['original_user'] or '（无用户发言）'}\n原助手回复：{item['original_assistant'] or '（无已核回复）'}\n"
              f"采用状态：{STATE_LABELS[item['action']]}\n更正内容：{item['correction'] or '（无）'}"+
              (f"\n最近管理时间（北京时间）：{display_time(item['changed_at'])}" if item['changed_at'] else ''))
        self.details.configure(state='normal');self.details.delete('1.0','end');self.details.insert('1.0',text);self.details.configure(state='disabled')
        self.correction.delete('1.0','end');self.correction.insert('1.0',item['correction'] or item['original_user'])

    def change(self,action):
        if self.selection is None:self.status.set('请先选择一条记录。');return
        item=dict(self.selection);correction=self.correction.get('1.0','end').strip() if action=='correct' else None
        if action=='correct' and not correction:self.status.set('请填写当前应采用的信息。');return
        self.status.set('正在保存所选记录的管理决定，原文不改写。')
        self.submit(lambda:self.memory.request('manage',turn_id=item['turn_id'],action=action,
            expected_revision=item['revision'],original_sha256=item['original_sha256'],
            command_id=uuid.uuid4().hex,correction=correction),self.changed)

    def changed(self,result):
        self.health_warning=('本地索引尚未准备完成，返回聊天时会再次核对；不会使用被停用的原文。'
            if result.get('index_errors') or result.get('correction_index_pending') else '')
        self.refresh()

    def export(self):
        if self.memory is None:return
        from tkinter import filedialog
        name=filedialog.asksaveasfilename(parent=self.window,title='导出个人记忆（含原文与管理记录）',
            defaultextension='.json',initialfile='贾维斯个人记忆.json',initialdir=str(Path.home()/'Documents'),
            filetypes=[('JSON记忆文件','*.json')])
        if not name:return
        path=Path(name)
        def write():
            value=self.memory.request('export')
            # No implicit overwrite of another user file, even after dialog selection.
            with path.open('x',encoding='utf-8') as output:json.dump(value,output,ensure_ascii=False,indent=2)
            return path
        self.submit(write,lambda destination:self.status.set(f'已导出到：{destination}。文件包含个人对话，请自行保管。'))

    def close(self):
        self.closing=True;self.status.set('正在关闭本地记忆管理，随后重新准备聊天；麦克风保持关闭。')
        for button in self.buttons:button.configure(state='disabled')
