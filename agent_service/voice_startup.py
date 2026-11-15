"""Full-screen transparent presentation; it never starts a microphone or model."""
import threading
import time

from .voice_startup_audio import play_greeting,cached_greeting


class StartupPresentation:
    def __init__(self,master,assets,config,device,*,target,finish,quiet=lambda:False,notify=lambda:None,handoff=lambda:None):
        self.master,self.assets,self.config,self.device=master,assets,config,device
        self.target,self.finish,self.quiet,self.notify=target,finish,quiet,notify
        self.handoff=handoff;self.handed_off=False;self.embodied=threading.Event()
        self.window=None;self.timer=None;self.thread=None;self.photo=None
        self.cancel=threading.Event();self.result=None;self.closed=False;self.leaving=None
        self.started=time.monotonic();self.phase='starting';self.history=[]

    @property
    def busy(self):return self.thread is not None and self.thread.is_alive()

    def begin(self):
        import tkinter as tk
        if self.config['enabled']:
            self.master.update_idletasks()
            self.geometry=self.master.geometry();self.title=self.master.title()
            self.protocol=self.master.protocol('WM_DELETE_WINDOW')
            self.topmost=self.master.attributes('-topmost')
            self.window=self.master;self.window.title('Jarvis · 全桌面启动')
            self.window.attributes('-fullscreen',True);self.window.attributes('-topmost',True)
            self.window.wm_attributes('-transparentcolor','')
            self.window.attributes('-alpha',0)
            self.width,self.height=self.master.winfo_screenwidth(),self.master.winfo_screenheight()
            self.canvas=tk.Canvas(self.window,width=self.width,height=self.height,bg='#060811',highlightthickness=0)
            self.canvas.place(x=0,y=0,relwidth=1,relheight=1)
            self.canvas.tk.call('raise',self.canvas._w)
            from .voice_materialization import MaterializationScene
            self.scene=MaterializationScene(self.assets,self.width,self.height,caption=self.config['greeting'])
            self.picture=self.canvas.create_image(0,0,anchor='nw')
            self.skip_button=tk.Button(self.window,text='跳过 · Esc',command=self.skip,bg='#191b2d',fg='#cdbde8',
                relief='flat',font=('Microsoft YaHei UI',11),padx=14,pady=8)
            self.skip_button.place(relx=1,x=-30,y=25,anchor='ne')
            self.mute_button=tk.Button(self.window,text='静音',command=self.silence,bg='#191b2d',fg='#cdbde8',
                relief='flat',font=('Microsoft YaHei UI',10),padx=12,pady=7)
            self.mute_button.place(relx=1,x=-30,y=82,anchor='ne')
            self.escape_binding=self.window.bind('<Escape>',lambda event:self.skip(),add='+')
            self.window.protocol('WM_DELETE_WINDOW',self.skip)
            self.started=time.monotonic() # Asset preparation must not skip the initial void.
            self.window.deiconify()
            self.window.focus_set()
            self._frame()
        if self.config['greeting_enabled'] and not self.quiet():
            self.thread=threading.Thread(target=self._greet,daemon=True);self.thread.start()
        else:self.result=dict(state='disabled_or_quiet')
        if self.window is None:self.embodied.set();self.phase='done';self.notify()

    def _greet(self):
        try:
            audio,receipt,hit=cached_greeting(self.config['greeting'],self._stopped)
            while not self.embodied.wait(.05):
                if self._stopped():break
            if self._stopped():self.result=dict(state='skipped',cache_hit=hit,cache=receipt)
            else:
                self.result=play_greeting(self.config['greeting'],self.device,self._stopped)
                self.result['cache_hit']=hit
        except Exception as exc:
            self.result=dict(state='skipped' if self.cancel.is_set() else 'failed',
                error=str(exc) if isinstance(exc,ValueError) else type(exc).__name__)
        finally:self.notify()

    def _stopped(self):return self.cancel.is_set() or self.quiet()

    def silence(self):
        self.cancel.set()
        if self.window is not None:self.mute_button.configure(text='开场语音已停止',state='disabled')

    def skip(self):
        self.silence()
        if self.leaving is None:self.leaving=time.monotonic()

    def _frame(self):
        from PIL import ImageTk
        if self.window is None or self.closed:return
        render_started=time.perf_counter()
        now=time.monotonic();elapsed=now-self.started
        if elapsed>=3.8:self.embodied.set()
        if self.leaving is None and (elapsed>=4.8 and self.result is not None or elapsed>=15):self.leaving=now
        leaving=0 if self.leaving is None else min(1,(now-self.leaving)/( .45 if self.cancel.is_set() else 1.3))
        self.phase=('leaving' if self.leaving is not None else 'void' if elapsed<.5 else
            'gathering' if elapsed<1.5 else 'materializing' if elapsed<3.8 else 'embodied')
        if not self.history or self.history[-1]['phase']!=self.phase:self.history.append(dict(phase=self.phase,at=elapsed))
        self.window.attributes('-alpha',min(1,elapsed/.25)*(1-max(0,(leaving-.65)/.35)))
        if leaving:self.skip_button.place_forget();self.mute_button.place_forget()
        if leaving>.65 and not self.handed_off:self.handed_off=True;self.handoff()
        image=self.scene.render(elapsed,leaving,self.target())
        self.photo=ImageTk.PhotoImage(image,master=self.window)
        self.canvas.itemconfigure(self.picture,image=self.photo)
        if leaving>=1:
            self._destroy();self.phase='done';self.history.append(dict(phase='done',at=elapsed));self.finish();return
        self.timer=self.master.after(max(1,round(40-(time.perf_counter()-render_started)*1000)),self._frame)

    def _destroy(self):
        if self.timer is not None:self.master.after_cancel(self.timer);self.timer=None
        if self.window is not None:
            self.canvas.destroy();self.skip_button.destroy();self.mute_button.destroy()
            self.window.unbind('<Escape>',self.escape_binding)
            self.window.attributes('-fullscreen',False)
            self.window.attributes('-topmost',self.topmost)
            self.window.attributes('-transparentcolor','')
            self.window.attributes('-alpha',1)
            self.window.geometry(self.geometry);self.window.title(self.title)
            self.window.protocol('WM_DELETE_WINDOW',self.protocol)
            self.window=None

    def close(self):
        self.closed=True;self.cancel.set();self._destroy()
