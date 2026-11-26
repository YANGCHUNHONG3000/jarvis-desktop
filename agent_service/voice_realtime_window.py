"""Continuous voice UI; enabled local wake arms capture after the opening ends."""
import json
from hashlib import sha256
import queue
import threading
import uuid

from .voice_cloud import ROOT, read_permission, pending_voice_reservations
from .voice_companion import device_info, ledger_rows
from .voice_realtime import AudioRuntime, RealtimeConversation
from .voice_interaction import read_interaction
from .voice_memory import VoiceMemory
from .voice_expression import VoiceExpression
from .voice_paths import data_path


class RealtimeWindow:
    def __init__(self):
        import tkinter as tk
        from tkinter import ttk
        from .voice_avatar import AvatarAssets,AvatarSettings,DesktopDragon
        read_permission()
        if pending_voice_reservations():
            raise ValueError('voice_prior_effect_unknown')
        self.device = device_info()
        self.interaction_mode, self.interaction_info = read_interaction()
        self.before = ledger_rows()
        self.folder = data_path('voice_realtime')/uuid.uuid4().hex
        self.folder.mkdir(parents=True)
        self.events = queue.Queue()
        self.engine = self.runtime = None
        self.memory = None
        self.expression = None
        self.preparation_error = None
        self.closing = False
        self.finished_turns = 0
        self.avatar=None
        self.startup=None
        self.startup_show_main=False
        self.auto_wake_started=False
        self.memory_management_pending=False
        self.memory_manager=None
        self.management_return=False
        from .voice_wake import WakeSettings
        self.wake_settings=WakeSettings();self.wake_enabled=self.wake_settings.read()['enabled']
        from .voice_capabilities import CapabilitySettings, CompanionCapabilities
        from .voice_workbuddy import VoiceWorkBuddy, VoiceWorkBuddySettings
        self.capability_settings=CapabilitySettings()
        self.workbuddy_settings=VoiceWorkBuddySettings()
        self.workbuddy=VoiceWorkBuddy(self.workbuddy_settings)
        self.capabilities=CompanionCapabilities(self.capability_settings,workbuddy=self.workbuddy)
        capability_names=self.capability_settings.read()
        self.pending_image=None
        self.rejected_segments = 0
        self.implementation = self.source_hashes()
        self.root = tk.Tk()
        from .voice_diagnostics import attach_tk,export_dialog,status_text
        attach_tk(self.root)
        self.root.withdraw()
        self.root.title('Jarvis · 实时语音陪聊')
        window_height=min(870,self.root.winfo_screenheight()-100)
        self.root.geometry(f'1280x{window_height}')
        self.root.configure(bg='#f8f7fc')
        style=ttk.Style(self.root);style.theme_use('clam')
        style.configure('TFrame',background='#f8f7fc')
        style.configure('TLabel',background='#f8f7fc',foreground='#443854',font=('Microsoft YaHei UI',10))
        style.configure('TCheckbutton',background='#f8f7fc',foreground='#443854',padding=3)
        style.configure('TButton',padding=(10,7),font=('Microsoft YaHei UI',10),background='#eee8f6',borderwidth=0)
        style.configure('Accent.TButton',background='#8060ad',foreground='white',padding=(16,9))
        style.map('Accent.TButton',background=[('active','#694a97'),('disabled','#cbbddd')])
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        shell=ttk.Frame(self.root);shell.pack(fill='both',expand=True)
        side=tk.Frame(shell,width=350,bg='#eee7f7');side.pack(side='left',fill='y');side.pack_propagate(False)
        tk.Label(side,text='J A R V I S',bg='#eee7f7',fg='#665080',font=('Segoe UI',22,'bold')).pack(pady=(28,4))
        tk.Label(side,text='认真听你说，也陪你慢慢想。',bg='#eee7f7',fg='#89759c',font=('Microsoft YaHei UI',11)).pack()
        self.avatar_assets=AvatarAssets()
        self.portrait_photo=self.avatar_assets.portrait_photo(self.root,(340,max(210,window_height-405)))
        tk.Label(side,image=self.portrait_photo,bg='#eee7f7',bd=0).pack(pady=(16,4))
        self.hero_status=tk.StringVar(value='正在准备陪伴…')
        tk.Label(side,textvariable=self.hero_status,bg='#eee7f7',fg='#685184',font=('Microsoft YaHei UI',12,'bold')).pack(pady=(10,6))
        tk.Label(side,text=('开场后本地待机，轻声叫“贾维斯”。' if self.wake_enabled else '点击开始，才会打开麦克风。')+
            '\n小龙娘可以拖动，也可以随时隐藏。',bg='#eee7f7',fg='#89759c',
            justify='center',font=('Microsoft YaHei UI',10)).pack(pady=(4,12))
        self.avatar_settings=AvatarSettings()
        self.avatar_enabled=tk.BooleanVar(value=self.avatar_settings.read()['enabled'])
        tk.Checkbutton(side,text='显示桌面小龙娘',variable=self.avatar_enabled,command=self.toggle_avatar,
            bg='#eee7f7',activebackground='#eee7f7',fg='#685184',font=('Microsoft YaHei UI',10)).pack()
        ttk.Button(side,text='开场演出与语音设置',command=self.startup_options).pack(pady=10)
        ttk.Button(side,text='导出诊断日志',command=lambda:export_dialog(self.root,self.status.set)).pack(pady=(0,5))
        self.diagnostic_note=tk.StringVar(value=status_text())
        tk.Label(side,textvariable=self.diagnostic_note,bg='#eee7f7',fg='#89759c',wraplength=310,
            font=('Microsoft YaHei UI',9)).pack(pady=(0,6))
        frame = ttk.Frame(shell, padding=(20,20,20,14))
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='贾维斯 · 连续语音对话', font=('Microsoft YaHei UI', 16)).pack(anchor='w')
        self.device_label=tk.StringVar(value='麦克风：'+self.device['input_name']+'；输出：'+self.device['output_name'])
        ttk.Label(frame,textvariable=self.device_label,wraplength=870,font=('Microsoft YaHei UI',11)).pack(anchor='w',pady=8)
        from .voice_devices import DevicePolicy
        self.device_auto=tk.BooleanVar(value=DevicePolicy().read()['enabled'])
        ttk.Checkbutton(frame,text='自动跟随Windows默认输入/输出（默认输出可能切换到扬声器）',
            variable=self.device_auto,command=self.toggle_device_auto).pack(anchor='w')
        self.device_status=tk.StringVar(value='正在准备设备检测。')
        ttk.Label(frame,textvariable=self.device_status,wraplength=870).pack(anchor='w')
        ttk.Label(frame, text=('耳机模式：按人声打断，不逐句验声纹。请保持使用耳机。'
            if self.interaction_mode == 'headphones' else '本人模式：每句通过声纹校验后才接话和打断。')).pack(anchor='w')
        ttk.Label(frame, text=('开场后自动本地待机，叫“贾维斯”开始聊，说“回到待机”重新待命。\n' if self.wake_enabled else
            '点击一次开始，就可以自然说话；停顿后自动回复，接着说就能继续聊。\n')+
            '播报时可以直接说话打断；随时点击停止关闭收音和播音。', wraplength=870).pack(anchor='w')
        buttons = ttk.Frame(frame)
        buttons.pack(fill='x', pady=14)
        self.start_button = ttk.Button(buttons, text='开始实时对话', command=self.start, state='disabled',style='Accent.TButton')
        self.start_button.pack(side='left')
        self.stop_button = ttk.Button(buttons, text='停止对话', command=self.stop, state='disabled')
        self.stop_button.pack(side='left', padx=12)
        ttk.Button(buttons,text='收起为桌宠',command=self.compact_to_avatar).pack(side='left')
        self.resume_history=tk.BooleanVar(value=True)
        self.resume_check=ttk.Checkbutton(frame,text='承接上次聊天（关闭后从新话题开始，保留历史记忆）',variable=self.resume_history)
        self.resume_check.pack(anchor='w',pady=4)
        self.memory_button=ttk.Button(frame,text='查看 / 管理记忆（先停止聊天）',command=self.manage_memory,state='disabled')
        self.memory_button.pack(anchor='w',pady=(2,6))
        from .voice_initiative import InitiativeStore
        self.initiative_store=InitiativeStore()
        self.initiative_enabled=tk.BooleanVar(value=self.initiative_store.read()['enabled'])
        proactive=ttk.Frame(frame);proactive.pack(fill='x')
        self.initiative_check=ttk.Checkbutton(proactive,text='允许主动陪伴（由LLM按画像决定，会产生API用量）',
            variable=self.initiative_enabled,command=self.toggle_initiative)
        self.initiative_check.pack(side='left')
        ttk.Button(proactive,text='现在保持安静',command=self.hush_initiative).pack(side='left',padx=6)
        ttk.Button(proactive,text='恢复主动陪伴',command=self.resume_initiative).pack(side='left')
        self.initiative_detail=tk.StringVar(value='主动陪伴仅在点击开始后运行；停止/关闭即停止，不需要唤醒词。')
        ttk.Label(frame,textvariable=self.initiative_detail,wraplength=870).pack(anchor='w',pady=3)
        options=ttk.Frame(frame);options.pack(fill='x',pady=4)
        self.search_enabled=tk.BooleanVar(value=capability_names['search'] is not None)
        self.vision_enabled=tk.BooleanVar(value=capability_names['vision'] is not None)
        self.fetch_enabled=tk.BooleanVar(value=capability_names['fetch'] is not None)
        ttk.Checkbutton(options,text='允许按需联网搜索',variable=self.search_enabled,command=self.save_capabilities).pack(side='left')
        ttk.Checkbutton(options,text='允许读取网页全文',variable=self.fetch_enabled,command=self.save_capabilities).pack(side='left',padx=8)
        ttk.Checkbutton(options,text='允许发送图片',variable=self.vision_enabled,command=self.save_capabilities).pack(side='left',padx=12)
        ttk.Label(options,text='DeepSeek · 开关对下一问题生效').pack(side='left')
        workbuddy_row=ttk.Frame(frame);workbuddy_row.pack(fill='x',pady=3)
        self.workbuddy_enabled=tk.BooleanVar(value=self.workbuddy_settings.read()['enabled'])
        ttk.Checkbutton(workbuddy_row,text='允许将明确的口述文本任务交给 WorkBuddy（会操作桌面）',
            variable=self.workbuddy_enabled,command=lambda:self.workbuddy_settings.save(self.workbuddy_enabled.get())).pack(side='left')
        ttk.Button(workbuddy_row,text='打开最近 WorkBuddy 成果',command=self.open_workbuddy_result).pack(side='left',padx=8)
        picture=ttk.Frame(frame);picture.pack(fill='x',pady=3)
        ttk.Button(picture,text='选择图片…',command=self.choose_image).pack(side='left')
        ttk.Button(picture,text='手动截图…',command=self.screenshot).pack(side='left',padx=6)
        ttk.Button(picture,text='移除图片',command=self.remove_image).pack(side='left')
        self.image_detail=tk.StringVar(value='未附图片；截图/选图先在本地预览，点击发送才上传。')
        ttk.Label(picture,textvariable=self.image_detail,wraplength=570).pack(side='left',padx=8)
        question=ttk.Frame(frame);question.pack(fill='x',pady=4)
        self.question=tk.StringVar()
        self.question_entry=ttk.Entry(question,textvariable=self.question)
        self.question_entry.pack(side='left',fill='x',expand=True)
        self.question_entry.bind('<Return>',lambda event:self.send_question())
        ttk.Button(question,text='发送问题 / 看图',command=self.send_question).pack(side='left',padx=8)
        ttk.Label(frame,text='可直接语音唤醒，或打字提问。图片只附到这次手动发送的问题。' if self.wake_enabled else
            '先点击“开始实时对话”；也可在这里打字提问。图片只附到这次手动发送的问题。').pack(anchor='w')
        ttk.Button(buttons, text='关闭', command=self.close).pack(side='right')
        self.status = tk.StringVar(value='正在准备对话，尚未打开麦克风。开场语音按你的设置播放。')
        ttk.Label(frame, textvariable=self.status, wraplength=870).pack(anchor='w', pady=8)
        self.log = tk.Text(frame, wrap='word', state='disabled', height=12,bg='#ffffff',fg='#40354f',
            relief='flat',bd=0,padx=14,pady=12,font=('Microsoft YaHei UI',10),spacing3=5,insertbackground='#8060ad')
        self.log.pack(fill='both', expand=True, pady=8)
        self.detail = tk.StringVar(value='等待开始。')
        ttk.Label(frame, textvariable=self.detail, wraplength=870).pack(anchor='w')
        self.avatar=DesktopDragon(self.root,self.avatar_assets,settings=self.avatar_settings,
            on_visibility=self._avatar_visibility,open_chat=self.show_chat,quiet=self.hush_initiative,stop=self.stop)
        from .voice_startup_audio import StartupSettings
        from .voice_startup import StartupPresentation
        self.startup_settings=StartupSettings()
        config=self.startup_settings.read()
        if config['enabled'] and self.avatar.window is not None:self.avatar.window.withdraw()
        self.startup=StartupPresentation(self.root,self.avatar_assets,config,self.device,
            target=self.startup_target,finish=self.finish_startup,quiet=self.startup_quiet,
            notify=lambda:self.events.put('startup_changed'),handoff=self.startup_handoff)
        self.startup.begin()
        if not config['enabled']:self.root.deiconify()
        self.root.update_idletasks() # Paint the portrait before native/local warmup finishes.
        self.save()
        self.prepare_thread = threading.Thread(target=self.prepare, daemon=True)
        self.prepare_thread.start()
        from .voice_device_switch import DeviceSwitch
        self.device_switch=DeviceSwitch(self)
        self.root.after(100, self.poll)

    def toggle_device_auto(self):
        try:self.device_switch.set_enabled(self.device_auto.get())
        except Exception:
            self.device_auto.set(self.device_switch.enabled)
            self.status.set('设备模式未更改，请停止聊天后检查当前设备或重新配置。')

    def replace_audio_device(self,device):
        # The supervisor calls only after the old session and all owners close.
        self.save()
        folder=data_path('voice_realtime')/uuid.uuid4().hex;folder.mkdir(parents=True)
        self.folder=folder;self.before=ledger_rows()
        self.device=device;self.device_label.set('麦克风：'+device['input_name']+'；输出：'+device['output_name'])
        self.engine=self.runtime=self.memory=self.expression=None
        self.finished_turns=0;self.rejected_segments=0;self.preparation_error=None
        self.management_return=True;self.start_button.configure(state='disabled')
        self.status.set('正在连接新设备并恢复当前有效记忆，开场语音不会重播。')
        self.prepare_thread=threading.Thread(target=self.prepare,daemon=True);self.prepare_thread.start()

    def _avatar_visibility(self,enabled):
        self.avatar_enabled.set(enabled)
        if not enabled and not self.closing and self.root.state()=='withdrawn':self.show_chat()

    def compact_to_avatar(self):
        if self.avatar is not None and not self.closing:
            self.avatar_enabled.set(True);self.avatar.show()
            self.root.withdraw();self.avatar.window.deiconify()

    def toggle_avatar(self):
        if self.avatar is None:return
        if self.avatar_enabled.get():self.avatar.show()
        else:self.avatar.hide()

    def show_chat(self):
        if not self.closing:
            self.startup_show_main=True
            if self.startup is not None and self.startup.window is not None:self.startup.skip()
            self.root.deiconify();self.root.lift()

    def startup_quiet(self):
        import time
        from .voice_initiative import quiet_now
        return quiet_now(self.initiative_store.read(),time.time())

    def startup_target(self):
        if self.avatar.window is not None:
            x,y=self.avatar.position;size=self.avatar.size
        else:
            config=self.avatar_settings.read();size=round(230*config['scale'])
            x=config['x'] if config['x'] is not None else self.root.winfo_screenwidth()-size-35
            y=config['y'] if config['y'] is not None else self.root.winfo_screenheight()-size-105
            x=max(0,min(x,self.root.winfo_screenwidth()-size));y=max(0,min(y,self.root.winfo_screenheight()-size-75))
        return x+size/2,y+26+size/2,size

    def finish_startup(self):
        if self.closing:return
        if self.avatar.window is not None:self.avatar.window.deiconify()
        if (self.startup_show_main or self.avatar.window is None or self.preparation_error
                or (self.startup.result or {}).get('state')=='failed'):self.root.deiconify()
        else:self.root.withdraw()
        self.save()

    def startup_handoff(self):
        import time
        if self.avatar.window is not None and not self.closing:
            self.avatar.wave_until=time.monotonic()+1.5
            self.avatar.window.deiconify()
            self.avatar.window.lower(self.root)

    def startup_options(self):
        import tkinter as tk
        from tkinter import ttk
        config=self.startup_settings.read()
        dialog=tk.Toplevel(self.root);dialog.title('开场演出与语音');dialog.transient(self.root)
        dialog.geometry('600x280')
        enabled=tk.BooleanVar(value=config['enabled']);spoken=tk.BooleanVar(value=config['greeting_enabled'])
        text=tk.StringVar(value=config['greeting'])
        wake=tk.BooleanVar(value=self.wake_settings.read()['enabled'])
        ttk.Checkbutton(dialog,text='启动时显示全桌面龙娘演出',variable=enabled).pack(anchor='w',padx=18,pady=(16,5))
        ttk.Checkbutton(dialog,text='启动时播放开场语音（静默时不播放）',variable=spoken).pack(anchor='w',padx=18,pady=5)
        ttk.Checkbutton(dialog,text='开场后自动本地开麦待唤醒，叫“贾维斯”才发送语音',variable=wake).pack(anchor='w',padx=18,pady=5)
        ttk.Label(dialog,text='开场白：').pack(anchor='w',padx=18,pady=4)
        ttk.Entry(dialog,textvariable=text).pack(fill='x',padx=18)
        note=tk.StringVar(value='首次或修改后合成一次，之后本地播放。保存后下次启动生效。')
        ttk.Label(dialog,textvariable=note).pack(anchor='w',padx=18,pady=9)
        def save():
            if not text.get().strip():note.set('请填写开场白。');return
            self.startup_settings.update(enabled=enabled.get(),greeting_enabled=spoken.get(),greeting=text.get().strip())
            self.wake_settings.update(enabled=wake.get())
            if not spoken.get() and self.startup is not None:self.startup.silence()
            dialog.destroy()
        ttk.Button(dialog,text='保存',command=save).pack(side='right',padx=18,pady=8)

    def update_avatar(self,status,stage=None,active=None,playback=None):
        from .voice_avatar import PlaybackPresentation
        if not hasattr(self,'avatar_playback'):self.avatar_playback=PlaybackPresentation()
        labels={'idle':'准备好啦，等你开口','rest':'已停下来，安静陪着你','thinking':'正在认真想…',
            'speaking':'正在和你说话','listening':'我在听，你慢慢说'}
        state=self.avatar_playback.state(status,stage,active,playback)
        if stage=='synthesizing' and state=='thinking':labels['thinking']='正在准备声音…'
        if self.engine is not None and hasattr(self.engine,'awake') and not self.engine.awake and status=='listening':
            self.hero_status.set('本地待机 · 轻声叫“贾维斯”')
            if self.avatar is not None:self.avatar.set_state('idle','待唤醒 · 贾维斯')
            return 'idle'
        self.hero_status.set(labels[state])
        if self.avatar is not None:self.avatar.set_state(state,labels[state])
        return state

    def prepare(self):
        runtime = None
        try:
            runtime = AudioRuntime(self.device)
            self.runtime = runtime
            if runtime.mode_info != self.interaction_info:
                raise ValueError('voice_realtime_interaction_changed')
            runtime.prepare()
            self.expression=VoiceExpression()
            self.memory=VoiceMemory()
            self.expression.prepare()
            from .voice_initiative import VoiceInitiative
            initiative=VoiceInitiative(store=self.initiative_store,notify=lambda:self.events.put('initiative_changed'))
            composition=RealtimeConversation;wake_options={}
            if getattr(self,'wake_enabled',False):
                from .voice_wake import ChineseKeywordSpotter,WakeConversation
                composition=WakeConversation;wake_options['wake_detector']=ChineseKeywordSpotter()
            self.engine = composition(runtime, notify=lambda: self.events.put('changed'),memory=self.memory,expression=self.expression,initiative=initiative,
                capabilities=self.capabilities,**wake_options)
            self.events.put('ready')
        except Exception as exc:
            from .voice_diagnostics import record_exception
            record_exception(exc)
            self.preparation_error = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            try:
                if runtime is not None:runtime.stop()
            except Exception as cleanup:
                self.preparation_error+=';audio_cleanup_'+type(cleanup).__name__
            finally:
                try:
                    if self.memory is not None:self.memory.close()
                except Exception as cleanup:
                    self.preparation_error+=';memory_cleanup_'+type(cleanup).__name__
                try:
                    if self.expression is not None:self.expression.close()
                except Exception as cleanup:
                    self.preparation_error+=';expression_cleanup_'+type(cleanup).__name__
            self.events.put('preparation_failed')

    def manage_memory(self):
        if self.closing:return
        if self.memory_manager is not None:
            self.memory_manager.window.lift();return
        if self.prepare_thread.is_alive():
            self.status.set('正在准备，请稍候再管理记忆。');return
        self.memory_management_pending=True;self.auto_wake_started=True
        self.memory_button.configure(state='disabled')
        self.stop()
        self.status.set('正在停止聊天并核对已发请求，完成后打开记忆管理。')

    def open_memory_panel(self):
        from .voice_memory_panel import MemoryPanel
        self.memory_management_pending=False
        self.memory_manager=MemoryPanel(self.root,on_close=self.memory_panel_closed)

    def memory_panel_closed(self):
        self.memory_manager=None
        if self.closing:return
        # Discard the stopped engine's cached history. The fresh preparation
        # restores only the current effective memory views, without opening mic.
        self.engine=self.runtime=self.memory=self.expression=None
        self.finished_turns=0;self.rejected_segments=0;self.preparation_error=None
        self.management_return=True;self.auto_wake_started=True
        self.resume_check.configure(state='normal')
        self.start_button.configure(state='disabled')
        self.status.set('正在重新准备聊天，麦克风保持关闭。')
        self.prepare_thread=threading.Thread(target=self.prepare,daemon=True);self.prepare_thread.start()

    def save_capabilities(self):
        self.capability_settings.save(search=self.search_enabled.get(),vision=self.vision_enabled.get(),fetch=self.fetch_enabled.get())
        if not self.vision_enabled.get():self.remove_image()

    def open_workbuddy_result(self):
        try:
            state=self.workbuddy.recent()
            if not state or state['state']!='collected':
                self.status.set('尚无已核验收回的 WorkBuddy 成果。');return
            path=self.workbuddy.store.folder(state['task_id'])/'collected'
            import os
            os.startfile(path)
        except (OSError,ValueError):
            self.status.set('WorkBuddy 成果目前无法核验，未打开其他目录。')

    def remove_image(self):
        self.pending_image=None
        self.image_detail.set('未附图片；截图/选图先在本地预览，点击发送才上传。')

    def preview_image(self, raw):
        import tkinter as tk
        from tkinter import ttk
        from io import BytesIO
        from PIL import Image, ImageTk
        from .voice_capabilities import normalize_image
        normalized=normalize_image(raw)
        preview=Image.open(BytesIO(normalized));preview.thumbnail((880,500))
        window=tk.Toplevel(self.root);window.title('本地图片预览 · 尚未上传')
        photo=ImageTk.PhotoImage(preview,master=window)
        label=ttk.Label(window,image=photo);label.image=photo;label.pack(padx=12,pady=12)
        ttk.Label(window,text='确认画面后使用此图；回到主窗口点击“发送问题 / 看图”才会上传给DeepSeek。').pack(padx=12,pady=6)
        def attach():
            if self.vision_enabled.get():
                self.pending_image=normalized
                self.image_detail.set('已选1张图片（仅本地）；输入问题后点击发送。')
            window.destroy()
        ttk.Button(window,text='使用此图',command=attach).pack(side='left',padx=12,pady=12)
        ttk.Button(window,text='取消',command=window.destroy).pack(side='right',padx=12,pady=12)
        window.transient(self.root);window.grab_set()

    def choose_image(self):
        from pathlib import Path
        from tkinter import filedialog
        if not self.vision_enabled.get():
            self.status.set('请先开启“允许发送图片”。');return
        path=filedialog.askopenfilename(parent=self.root,title='选择要问的图片（本地预览）',
            filetypes=[('图片','*.png *.jpg *.jpeg *.webp *.gif')])
        if path:
            try:
                selected=Path(path)
                if selected.stat().st_size>32*1024*1024:raise ValueError('image_too_large')
                self.preview_image(selected.read_bytes())
            except (OSError,ValueError):self.status.set('图片无法读取，请选择32MB以内的静态图片。')

    def screenshot(self):
        if not self.vision_enabled.get():
            self.status.set('请先开启“允许发送图片”。');return
        self.root.withdraw()
        pet_window=self.avatar.window if self.avatar is not None else None
        if pet_window is not None:pet_window.withdraw()
        def capture():
            if self.closing:return
            from io import BytesIO
            from PIL import ImageGrab
            try:
                out=BytesIO();ImageGrab.grab(all_screens=False).save(out,format='PNG')
                self.root.deiconify();self.preview_image(out.getvalue())
            except (OSError,ValueError):
                self.root.deiconify();self.status.set('截图未完成，可以改用“选择图片”。')
            finally:
                if not self.closing and self.avatar is not None and self.avatar.window is pet_window and pet_window is not None:
                    pet_window.deiconify()
        self.root.after(300,capture)

    def send_question(self):
        if self.memory_management_pending or self.memory_manager is not None:return
        try:
            if self.engine is None:raise ValueError('not_ready')
            images=(self.pending_image,) if self.pending_image is not None and self.vision_enabled.get() else ()
            self.engine.submit_question(self.question.get(),images)
            self.question.set('');self.remove_image()
        except ValueError:
            self.status.set('请先点击“开始实时对话”，再输入问题并发送。尚未发送图片。')

    def save(self):
        state = self.engine.snapshot() if self.engine else {'status': 'preparing', 'turns': []}
        current = ledger_rows()
        state.update(device=self.device, preparation_error=self.preparation_error,
            implementation_sha256=self.implementation,
            prior_ledger_rows_changed=[k for k, v in self.before.items() if current.get(k) != v],
            new_reservation_ids=sorted(set(current)-set(self.before)))
        if hasattr(self,'device_switch'):state['device_switch']=self.device_switch.diagnostics()
        if self.startup is not None:
            state['startup']=dict(phase=self.startup.phase,history=self.startup.history,
                busy=self.startup.busy,result=self.startup.result)
        temporary = self.folder/'state.tmp'
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(self.folder/'state.json')
        from .voice_diagnostics import record_snapshot
        record_snapshot(state)
        if self.engine and self.engine.done.is_set():
            (self.folder/'invariants.json').write_text(json.dumps(state['invariants'],
                ensure_ascii=False, indent=2), encoding='utf-8')

    def start(self,auto=False):
        if self.memory_management_pending or self.memory_manager is not None:return
        if hasattr(self,'device_switch') and self.device_switch.enabled and (self.device_switch.busy or
                not auto and self.engine is not None and self.engine.done.is_set()):
            if not auto:self.device_switch.manual_start()
            self.status.set('等待设备连接完成后自动继续。');return
        if self.engine is None or self.closing:
            return
        if self.startup is not None and (self.startup.busy or self.startup.window is not None):
            self.status.set('正在结束开场，请稍候或按 Esc 跳过；已发请求会继续核账。');return
        if self.source_hashes() != self.implementation:
            self.status.set('代码已更新，请关闭此窗口，再重新打开实时对话。尚未打开麦克风。')
            self.start_button.configure(state='disabled')
            return
        if hasattr(self.engine,'set_awake') and not auto:self.engine.set_awake(True,'manual_start')
        if self.engine.thread is not None:return
        self.start_button.configure(state='disabled')
        if not self.resume_history.get():self.engine.new_topic()
        self.resume_check.configure(state='disabled')
        self.stop_button.configure(state='normal')
        self.status.set('正在打开收音和播音设备……')
        self.management_return=False
        if hasattr(self,'device_switch'):self.device_switch.started()
        self.engine.start()

    def toggle_initiative(self):
        try:
            if self.engine is not None:
                self.engine.initiative.set_enabled(self.initiative_enabled.get())
                if not self.initiative_enabled.get() and self.engine.active is not None and self.engine.active.row.get('origin')=='initiative':
                    self.engine.interrupt('initiative_disabled')
            else:self.initiative_store.enable(self.initiative_enabled.get())
        except Exception:
            self.status.set('主动陪伴暂未启用，请核对调度依赖或另一会话占用。')
        self.save()

    def hush_initiative(self):
        if self.startup is not None:self.startup.silence()
        if self.engine is not None:
            if hasattr(self.engine,'standby'):self.engine.standby('user_requested_quiet')
            else:
                self.engine.initiative.hush()
                self.engine.interrupt('user_requested_quiet')
        else:self.initiative_store.hush()
        self.initiative_detail.set('已保持安静，普通问答不会自动恢复主动联系。')
        self.save()

    def resume_initiative(self):
        if self.engine is not None:self.engine.initiative.resume()
        else:self.initiative_store.resume()
        self.initiative_detail.set('已解除安静要求；勾选主动陪伴并开始对话后由LLM决定联系时机。')
        self.save()

    @staticmethod
    def source_hashes():
        files = ['run_jarvis_voice_cloud.py', 'agent_service/voice_realtime.py',
            'agent_service/voice_realtime_window.py', 'agent_service/voice_cloud.py', 'agent_service/voice_owner.py',
            'agent_service/voice_interaction.py', 'agent_service/voice_headphones.py',
            'agent_service/voice_reply_audio.py', 'agent_service/voice_companion.py', 'agent_service/model.py',
            'agent_service/voice_rejection_review.py',
            'agent_service/voice_memory.py','agent_service/voice_memory_worker.py','agent_service/voice_memory_backend.py',
            'agent_service/voice_turn_end.py','agent_service/_vendor/smart_turn_features.py',
            'agent_service/voice_expression.py','agent_service/voice_emotion.py','agent_service/voice_affect.py','agent_service/voice_affect_worker.py',
            'personas/jarvis_companion.json','data/voice_persona.json',
            'controller.py', 'audio/capture.py', 'audio/player.py', 'audio/playback_buffer.py',
            'audio/echo/webrtc.py', 'audio/speech_gate.py', 'asr/speaker_verify.py']
        files += ['agent_service/voice_paths.py','agent_service/voice_credentials.py',
                  'agent_service/voice_devices.py','agent_service/voice_time.py',
                  'agent_service/voice_initiative.py','agent_service/voice_initiative_policy.py']
        files += ['agent_service/voice_capabilities.py','agent_service/voice_search.py','agent_service/voice_fetch.py']
        files += ['agent_service/voice_workbuddy.py','agent_service/workbuddy_bridge.py',
            'agent_service/workbuddy_desktop.py','agent_service/workbuddy_desktop_native.py',
            'agent_service/windows_input.py','agent_service/windows_pointer.py']
        files += ['agent_service/voice_memory_policy.py','agent_service/voice_memory_panel.py','agent_service/voice_diagnostics.py',
            'agent_service/voice_device_switch.py','agent_service/voice_device_watch.py','agent_service/voice_streaming.py']
        files += ['agent_service/voice_avatar.py','assets/voice_avatar/manifest.json',
            'assets/voice_avatar/dragon-portrait.png','assets/voice_avatar/dragon-chibi-atlas.png']
        files += ['agent_service/voice_startup.py','agent_service/voice_startup_audio.py']
        files += ['agent_service/voice_materialization.py','agent_service/voice_wake.py','assets/voice_wake/model.json']
        result = {name: sha256((ROOT/name).read_bytes()).hexdigest() for name in files if (ROOT/name).is_file()}
        override = data_path('voice_persona.json')
        if override.is_file():
            result['user_persona'] = sha256(override.read_bytes()).hexdigest()
        return result

    def stop(self,device_switch=False):
        if not device_switch:
            self.auto_wake_started=True
            if hasattr(self,'device_switch'):self.device_switch.cancel_resume()
        if self.startup is not None:self.startup.silence()
        self.start_button.configure(state='disabled')
        self.stop_button.configure(state='disabled')
        if self.engine is not None:
            if self.engine.thread is None:
                # Closing before Start must not open either audio device.
                self.engine.request_stop()
                self.engine.thread = threading.Thread(target=self.engine.run_cleanup_only, daemon=True)
                self.engine.thread.start()
            else:
                self.engine.request_stop()
        self.status.set('正在停止收音和播音，并核对已经发出的请求。')

    def close(self):
        self.closing = True
        if hasattr(self,'device_switch'):self.device_switch.close()
        if self.memory_manager is not None:self.memory_manager.close()
        if self.startup is not None:self.startup.close()
        if self.avatar is not None:self.avatar.close()
        if self.engine is not None:
            self.stop()
        elif not self.prepare_thread.is_alive() and not (self.startup and self.startup.busy):
            self.root.destroy()

    def poll(self):
        if hasattr(self,'diagnostic_note'):
            from .voice_diagnostics import status_text
            self.diagnostic_note.set(status_text())
        changed = False
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            changed = True
            if event == 'ready' and not self.closing:
                self.update_avatar('ready')
                self.start_button.configure(state='normal')
                self.memory_button.configure(state='normal')
                restored=self.engine.memory_state.get('restored_turns',0)
                cues=('豆包情绪随识别返回，缺失时按文字回应' if getattr(self.expression,'asr_emotion',False)
                    else '语气辅助已就绪' if not self.expression.error else '语气辅助未就绪，先按文字回应')
                self.status.set(f'就绪。{self.expression.info["description"]}；{cues}。已恢复最近{restored}轮聊天。'+
                    ('开场后自动本地待唤醒。' if self.wake_enabled else '点击开始即可说话。'))
                if self.management_return:
                    self.status.set('已按当前有效记忆重新准备。点击“开始实时对话”恢复；麦克风保持关闭。')
            elif event == 'preparation_failed':
                self.memory_button.configure(state='normal')
                self.update_avatar('failed')
                self.status.set('本地语音或记忆准备失败：'+self.preparation_error+'。尚未开启收音，开场语音回执单独保留。')
                self.startup_show_main=True
                if self.startup is not None:self.startup.skip()
                self.root.deiconify()
            elif event == 'startup_changed' and not self.closing:
                if (self.startup.result or {}).get('state')=='failed':
                    self.status.set('开场语音未完成，本次已跳过；仍可开始对话。失败回执保留，不会自动重试。')
        if self.closing and self.engine is not None and self.engine.thread is None:
            self.stop()
        if self.engine and changed:
            snapshot = self.engine.snapshot()
            rows = snapshot['turns']
            while self.finished_turns < len(rows) and rows[self.finished_turns].get('state') in {'completed', 'failed'}:
                row = rows[self.finished_turns]
                self.log.configure(state='normal')
                heading=('贾维斯主动联系：' if row.get('origin')=='initiative' else
                         '你：'+row.get('input', '（未取得文字）')+'\n贾维斯：')
                self.log.insert('end', heading+row.get('reply', '（保持安静）' if row.get('quiet_requested') else '（无回复）')+'\n'
                    +('本轮被打断。' if row.get('interrupted') else '本轮：'+row['state'])+'\n\n')
                if row.get('error_code')=='voice_initiative_feedback_rejected':
                    self.log.insert('end','这次主动安排未通过校验，没有生效；未播报承诺，也不会自动重试。你可以重新说明安排。\n\n')
                task_result=row.get('workbuddy_result') or row.get('workbuddy') or {}
                if task_result.get('state')=='completed':
                    self.log.insert('end','WorkBuddy 成果已核验收回：'+task_result['directory']+'\n\n')
                for source in row.get('sources',[]):
                    tag=f'source_{self.finished_turns}_{source["id"]}'
                    self.log.insert('end',f'[{source["id"]}] {source["title"]}\n')
                    if source.get('read_status')=='read':
                        self.log.insert('end',f'已读提取正文 · {source["content_characters"]} 字符\n')
                    elif source.get('read_status')=='unavailable':
                        self.log.insert('end','原文未能读取 · '+source.get('read_error','unavailable')+'\n')
                    else:self.log.insert('end','仅搜索摘要\n')
                    self.log.insert('end',source['url']+'\n',tag)
                    self.log.tag_configure(tag,foreground='#1464aa',underline=True)
                    def open_source(event, url=source['url']):
                        import webbrowser
                        webbrowser.open(url)
                    self.log.tag_bind(tag,'<Button-1>',open_source)
                self.log.see('end')
                self.log.configure(state='disabled')
                self.finished_turns += 1
            active = next((r for r in reversed(rows) if r.get('state') == 'processing'), None)
            presentation=self.update_avatar(snapshot['status'],active.get('stage') if active else None,
                active,snapshot.get('playback'))
            if snapshot['status'] == 'listening':
                stage = active.get('stage') if active else None
                labels = {'recognizing': '正在识别……', 'thinking': '正在想怎么回应……',
                    'reading_question':'正在读取问题……','searching':'正在联网查资料……',
                    'thinking_after_search':'正在依据搜索结果回答……',
                    'selecting_webpages':'正在选择要读的网页……','reading_webpage':'正在读取网页正文……',
                    'thinking_after_read':'正在依据网页正文回答……',
                    'preparing_workbuddy':'正在准备 WorkBuddy 任务……',
                    'authorizing_workbuddy':'正在核对本轮语音策略……',
                    'delegating_workbuddy':'正在自动投递到 WorkBuddy，请暂勿操作鼠标键盘……',
                    'waiting_workbuddy':'WorkBuddy 正在处理，完成后会收回成果并告诉你……',
                    'reading_workbuddy_result':'正在核验 WorkBuddy 成果……',
                    'summarizing_workbuddy':'成果已收回，正在准备语音说明……',
                    'synthesizing': ('贾维斯正在说话，你可以开口打断。' if presentation=='speaking'
                        else '正在准备语音，你仍可以开口。')}
                self.status.set(labels.get(stage, '正在聆听，可以直接说话。'))
                if snapshot.get('wake',{}).get('enabled') and not snapshot['wake']['awake']:
                    self.status.set('麦克风仅在本机待唤醒；叫“贾维斯”开始聊，未唤醒的语音不上传。')
                if active:
                    self.detail.set('你：'+active.get('input', '…')+'\n贾维斯：'+active.get('reply', '…'))
            elif snapshot['status'] == 'draining':
                self.status.set('已关闭收音和播音，正在核对已发请求；不会继续派发。')
            elif snapshot['done']:
                self.status.set('已停止。'+('原因：'+snapshot['error_code'] if snapshot['error_code'] else '麦克风已关闭。'))
                self.stop_button.configure(state='disabled')
            self.save()
        elif changed:
            self.save()
        if self.engine is not None:
            policy=self.engine.initiative.diagnostics()
            label=('已暂停主动联系' if not policy['enabled'] else '保持安静' if policy['quiet'] else
                   '策略暂停，等待新的明确互动' if policy['review_hold'] else
                   '正在判断是否适合联系' if policy['planning'] else '等待LLM选择的下一次时机')
            self.initiative_detail.set(label+(' · 下次复核：'+policy['next_review_at'] if policy['next_review_at'] else '')+
                (' · '+policy['error'] if policy['error'] else ''))
        if self.runtime is not None and self.runtime.started:
            rejected = self.runtime.admission.rejected_segments
            if rejected > self.rejected_segments:
                self.rejected_segments = rejected
                self.detail.set('刚才没有检测到连续人声，仍在聆听。' if self.interaction_mode == 'headphones'
                                else '刚才这一段声音未通过声纹筛选，仍在聆听。')
        if (self.memory_management_pending and not self.closing and not self.prepare_thread.is_alive()
                and (self.engine is None or self.engine.done.is_set())):
            self.open_memory_panel()
        if (self.engine is not None and self.engine.thread is None and not self.closing
                and not self.memory_management_pending and self.memory_manager is None):
            self.start_button.configure(state='disabled' if self.startup and
                (self.startup.busy or self.startup.window is not None) else 'normal')
            if (self.wake_enabled and not self.auto_wake_started and self.startup is not None
                    and not (hasattr(self,'device_switch') and self.device_switch.busy)
                    and self.startup.phase=='done' and not self.startup.busy):
                self.auto_wake_started=True;self.start(auto=True)
        if self.closing and self.memory_manager is None and not (self.startup and self.startup.busy) and (self.engine and self.engine.done.is_set()
                or self.engine is None and not self.prepare_thread.is_alive()):
            self.save()
            self.root.destroy()
            return
        if hasattr(self,'device_switch'):self.device_switch.tick()
        if hasattr(self,'device_status'):
            switching=self.device_switch
            self.device_status.set('自动设备检测暂不可用，请检查依赖或查看诊断。' if switching.error and switching.phase=='idle' else
                '等待设备接入…' if switching.phase=='waiting_device' else '正在自动重连设备…' if switching.busy else
                '跟随系统默认设备；停止对话后不会因拔插自动开麦。' if switching.enabled else '当前固定设备，关闭自动切换。')
        self.root.after(100, self.poll)
