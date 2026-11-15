"""Offline presentation only: artwork, persistent visibility and a Tk desktop companion.

Transparent Tk shell / drag interaction adapted from MIT WorkBuddy-pet.
See _vendor/WORKBUDDY-PET-LICENSE. No upstream hooks, log polling or global input.
"""
from hashlib import sha256
import json
import math
from pathlib import Path
import time

from .voice_paths import ROOT, data_path

ASSET_DIR=ROOT/'assets/voice_avatar'
COLOR_KEY='#ff00ff'


class AvatarSettings:
    def __init__(self,path=None):
        self.path=Path(path) if path is not None else data_path('voice-avatar.json')

    def read(self):
        value={'schema':1,'enabled':True,'x':None,'y':None,'scale':1.0}
        if self.path.exists():value.update(json.loads(self.path.read_text(encoding='utf-8')))
        if (value['schema']!=1 or type(value['enabled']) is not bool
                or any(v is not None and type(v) is not int for v in (value['x'],value['y']))
                or type(value['scale']) not in (int,float) or not .65<=value['scale']<=1.5):
            raise ValueError('voice_avatar_settings_invalid')
        return value

    def update(self,**changes):
        current=self.read();current.update(changes)
        self.path.parent.mkdir(parents=True,exist_ok=True)
        temp=self.path.with_suffix('.tmp')
        temp.write_text(json.dumps(current,ensure_ascii=False,indent=2),encoding='utf-8')
        temp.replace(self.path)
        return current


class AvatarAssets:
    def __init__(self,folder=ASSET_DIR):
        from PIL import Image
        folder=Path(folder)
        manifest=json.loads((folder/'manifest.json').read_text(encoding='utf-8'))
        self.images={}
        for name in ('dragon-portrait.png','dragon-chibi-atlas.png'):
            raw=(folder/name).read_bytes()
            if sha256(raw).hexdigest()!=manifest['files'][name]['sha256']:
                raise ValueError('voice_avatar_asset_changed')
            with Image.open(folder/name) as im:
                if im.mode!='RGBA' or im.getchannel('A').getextrema()[0]!=0:
                    raise ValueError('voice_avatar_alpha_invalid')
                self.images[name]=im.copy()
        self.portrait=self.images['dragon-portrait.png']
        atlas=self.images['dragon-chibi-atlas.png']
        if atlas.width%3 or atlas.height%2:raise ValueError('voice_avatar_atlas_invalid')
        w,h=atlas.width//3,atlas.height//2
        self.frames=[atlas.crop((col*w,row*h,(col+1)*w,(row+1)*h)) for row in range(2) for col in range(3)]

    def portrait_photo(self,master,size):
        from PIL import Image,ImageTk
        image=self.portrait.copy();image.thumbnail(size,Image.Resampling.LANCZOS)
        return ImageTk.PhotoImage(image,master=master)

    def sprite_photos(self,master,size):
        from PIL import Image,ImageTk
        result=[]
        for source in self.frames:
            image=source.resize((size,size),Image.Resampling.LANCZOS)
            # Tk's Win32 color-key window needs a display mask. Preserve the
            # original generated RGBA files, use only an in-memory mask here.
            image.putalpha(image.getchannel('A').point(lambda a:255 if a>=128 else 0))
            result.append(ImageTk.PhotoImage(image,master=master))
        return result


def avatar_state(session_status,stage=None):
    if session_status in ('preparing','ready'):return 'idle'
    if session_status in ('draining','stopped','failed'):return 'rest'
    if stage=='synthesizing':return 'speaking'
    if stage in ('thinking','searching','reading_webpage','selecting_webpages','thinking_after_read','thinking_after_search'):
        return 'thinking'
    return 'listening'


class PlaybackPresentation:
    """GUI-only observation of existing player progress; no audio state changes."""
    def __init__(self,*,clock=time.monotonic):
        self.clock=clock;self.identifier=None;self.rendered=0;self.last_advance=None

    def state(self,status,stage,turn=None,playback=None):
        if status!='listening' or stage!='synthesizing' or not turn or turn.get('interrupted'):
            self.identifier=None;self.rendered=0;self.last_advance=None
            return 'listening' if status=='listening' and turn and turn.get('interrupted') else avatar_state(status,stage)
        identifier=turn['id'];value=playback or {}
        if identifier!=self.identifier:
            self.identifier=identifier;self.rendered=0;self.last_advance=None
        count=value.get('rendered_pcm_bytes',0) if value.get('conversation_id')==identifier else 0
        now=self.clock()
        if type(count) is int and count>self.rendered:
            self.rendered=count;self.last_advance=now
        # Bridge normal GUI polls, but don't keep speaking through a stalled TTS.
        return 'speaking' if self.last_advance is not None and now-self.last_advance<=.2 else 'thinking'


class DesktopDragon:
    def __init__(self,master,assets,*,settings=None,on_visibility=lambda enabled:None,
                 open_chat=lambda:None,quiet=lambda:None,stop=lambda:None):
        self.master,self.assets=master,assets
        self.settings=settings if settings is not None else AvatarSettings()
        self.on_visibility,self.open_chat=on_visibility,open_chat
        self.quiet,self.stop=quiet,stop
        self.window=None;self.timer=None;self.dragging=False;self.state='idle';self.label='准备中'
        self.wave_until=0;self.closed=False
        if self.settings.read()['enabled']:self.show()

    def show(self):
        import tkinter as tk
        if self.closed:return
        self.settings.update(enabled=True)
        if self.window is not None:self.window.deiconify();return
        config=self.settings.read();self.size=round(230*config['scale'])
        self.window=tk.Toplevel(self.master)
        self.window.title('Jarvis · 桌面小龙娘')
        self.window.overrideredirect(True)
        self.window.attributes('-topmost',True)
        self.window.wm_attributes('-transparentcolor',COLOR_KEY)
        self.window.configure(bg=COLOR_KEY)
        self.canvas=tk.Canvas(self.window,width=self.size,height=self.size+43,bg=COLOR_KEY,highlightthickness=0)
        self.canvas.pack()
        self.photos=self.assets.sprite_photos(self.window,self.size)
        self.picture=self.canvas.create_image(self.size//2,26+self.size//2,image=self.photos[0])
        self.caption=self.canvas.create_text(self.size//2,self.size+28,text=self.label,fill='#5a467b',
            font=('Microsoft YaHei UI',10,'bold'))
        self.close_button=tk.Button(self.window,text='×',command=self.hide,bg='#eee5fa',fg='#6c5489',
            relief='flat',bd=0,font=('Segoe UI',12),cursor='hand2',takefocus=False)
        self.close_button.place(x=self.size-27,y=0,width=25,height=24)
        self.canvas.bind('<ButtonPress-1>',self._press)
        self.canvas.bind('<B1-Motion>',self._drag)
        self.canvas.bind('<ButtonRelease-1>',self._release)
        self.canvas.bind('<Double-Button-1>',lambda event:self.open_chat())
        self.window.bind('<Escape>',lambda event:self.hide())
        self.window.protocol('WM_DELETE_WINDOW',self.hide)
        self.menu=tk.Menu(self.window,tearoff=0)
        self.menu.add_command(label='打开对话窗口',command=self.open_chat)
        self.menu.add_command(label='现在保持安静',command=self.quiet)
        self.menu.add_command(label='停止对话',command=self.stop)
        self.menu.add_separator()
        self.menu.add_command(label='隐藏小龙娘',command=self.hide)
        self.canvas.bind('<Button-3>',lambda event:self.menu.tk_popup(event.x_root,event.y_root))
        x=config['x'];y=config['y']
        self.move(x if x is not None else self.master.winfo_screenwidth()-self.size-35,
            y if y is not None else self.master.winfo_screenheight()-self.size-105)
        self.wave_until=time.monotonic()+1.5
        self.on_visibility(True);self._animate()

    def move(self,x,y):
        x=max(0,min(round(x),self.master.winfo_screenwidth()-self.size))
        y=max(0,min(round(y),self.master.winfo_screenheight()-self.size-75))
        self.position=(x,y)
        self.window.geometry(f'{self.size}x{self.size+43}+{x}+{y}')
        return x,y

    def _press(self,event):
        self.dragging=True
        self.drag_offset=(event.x_root-self.window.winfo_x(),event.y_root-self.window.winfo_y())

    def _drag(self,event):
        if self.dragging:self.move(event.x_root-self.drag_offset[0],event.y_root-self.drag_offset[1])

    def _release(self,event):
        if not self.dragging:return
        self.dragging=False
        # Configure events can lag behind button release (also when unmapped).
        # Persist the last clamped request, not stale native coordinates.
        self.settings.update(x=self.position[0],y=self.position[1])
        self.wave_until=time.monotonic()+.8

    def set_state(self,state,label=None):
        self.state=state
        if label is not None:self.label=label

    def _animate(self):
        if self.window is None or self.closed:return
        now=time.monotonic()
        frame=(5 if now<self.wave_until else 3 if self.state=='thinking' else
            4 if self.state=='speaking' and int(now*5)%2 else 2 if self.state=='listening' else
            1 if self.state=='rest' or now%4<.16 else 0)
        self.canvas.itemconfigure(self.picture,image=self.photos[frame])
        self.canvas.coords(self.picture,self.size//2,26+self.size//2+math.sin(now*2)*2)
        self.canvas.itemconfigure(self.caption,text=self.label)
        self.timer=self.master.after(100,self._animate)

    def hide(self):
        self.settings.update(enabled=False)
        self._destroy();self.on_visibility(False)

    def _destroy(self):
        if self.timer is not None:self.master.after_cancel(self.timer);self.timer=None
        if self.window is not None:self.window.destroy();self.window=None

    def close(self):
        self.closed=True;self._destroy() # Application exit preserves the visibility preference.
