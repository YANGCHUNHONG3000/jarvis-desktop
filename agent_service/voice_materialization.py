"""CPU scene renderer: void, converging light, emissive dissolve, embodied portrait.

Visual pattern researched against Codrops Emissive Dissolve Effect (README declares MIT).
No upstream Three.js/shader runtime or artwork is copied; existing Pillow assets
are composed here for the installed Windows/Tk frontend.
"""
import math
from pathlib import Path
import numpy as np
from PIL import Image,ImageDraw,ImageFilter,ImageFont


def smooth(value):
    value=max(0,min(1,value));return value*value*(3-2*value)


class MaterializationScene:
    def __init__(self,assets,width,height,caption='你好，我在'):
        self.caption=caption
        # Particle/glow field is deliberately lower resolution; the embodied
        # portrait is composited at output resolution to keep the face sharp.
        self.output=(width,height);self.scale=min(1,960/width,600/height)
        self.solid=assets.portrait.copy();self.solid.thumbnail((height*.9,height*.9),Image.Resampling.LANCZOS)
        self.width,self.height=round(width*self.scale),round(height*self.scale)
        w,h=self.width,self.height;rng=np.random.default_rng(214)
        y,x=np.mgrid[0:h,0:w];radius=((x/w-.5)*1.1)**2+((y/h-.49)*.72)**2
        cloud=np.exp(-radius*9)
        self.background=Image.fromarray(np.stack([6+cloud*12,8+cloud*9,17+cloud*24],axis=-1).astype('uint8')).convert('RGBA')
        self.portrait=assets.portrait.copy();self.portrait.thumbnail((h*.9,h*.9),Image.Resampling.LANCZOS)
        self.chibi=assets.frames[5]
        pw,ph=self.portrait.size;alpha=np.asarray(self.portrait.getchannel('A'),dtype=np.float32)/255
        coarse=Image.fromarray(rng.integers(0,256,(64,40),dtype='uint8')).resize((pw,ph),Image.Resampling.BICUBIC)
        yy,xx=np.mgrid[0:ph,0:pw];distance=np.sqrt(((xx/pw-.5)*.8)**2+((yy/ph-.45)*.75)**2)
        # A coherent rising front keeps the figure readable, with fine noise
        # at its glowing boundary instead of large holes across the face.
        field=.75*(1-yy/ph)+.17*np.asarray(coarse)/255+.08*distance
        self.field=(field-field.min())/(field.max()-field.min());self.alpha=alpha
        alpha_image=self.portrait.getchannel('A')
        outline=np.asarray(alpha_image.filter(ImageFilter.MaxFilter(5)),dtype=np.float32)-np.asarray(alpha_image.filter(ImageFilter.MinFilter(5)),dtype=np.float32)
        self.outline=np.maximum(0,outline)/255
        sy,sx=np.nonzero(alpha>.5);chosen=rng.integers(0,len(sx),400)
        self.dest=np.column_stack((sx[chosen]-pw/2+w/2,sy[chosen]-ph/2+h*.49))
        angles=rng.uniform(0,math.tau,400);radii=rng.uniform(.35,1.1,400)
        self.origins=np.column_stack((w/2+np.cos(angles)*radii*w,h*.49+np.sin(angles)*radii*h))
        self.sizes=rng.uniform(.65,1.7,400);self.stars=rng.random((100,3))
        font=Path('C:/Windows/Fonts/msyh.ttc')
        self.font=ImageFont.truetype(str(font),max(14,round(h*.026))) if font.exists() else ImageFont.load_default()

    def render(self,elapsed,leaving,target):
        w,h=self.width,self.height;scene=self.background.copy();draw=ImageDraw.Draw(scene)
        form=smooth((elapsed-.8)/3);shrink=1-(1-max(0,min(1,leaving)))**3
        for sx,sy,seed in self.stars:
            value=round(65+50*math.sin(elapsed*.7+seed*10))
            x,y=sx*w,sy*h;draw.ellipse((x,y,x+1,y+1),fill=(value,value,round(value*1.2),255))
        gather=smooth((elapsed-.35)/2.7)
        light=Image.new('RGBA',(w,h));pen=ImageDraw.Draw(light)
        particle_strength=math.sin(math.pi*min(1,max(0,(elapsed-.2)/4.0)))*(1-shrink)
        for index,((ox,oy),(dx,dy)) in enumerate(zip(self.origins,self.dest)):
            spiral=(1-gather)*math.sin(elapsed*1.1+index)*28
            x=ox+(dx-ox)*gather+spiral;y=oy+(dy-oy)*gather
            size=self.sizes[index];a=round(max(0,particle_strength)*210)
            color=(179,158,255,a)
            pen.ellipse((x-size,y-size,x+size,y+size),fill=color)
            if index%4==0:
                vx,vy=(dx-ox)*(1-gather)*.018,(dy-oy)*(1-gather)*.018
                pen.line((x-vx,y-vy,x,y),fill=(142,150,255,a//2),width=1)
        halo=light.resize((w//2,h//2),Image.Resampling.BILINEAR).filter(ImageFilter.GaussianBlur(3)).resize((w,h),Image.Resampling.BILINEAR)
        scene.alpha_composite(halo)
        scene.alpha_composite(light)
        # Smooth noise threshold creates a luminous moving boundary rather
        # than changing the opacity of one already complete flat rectangle.
        reveal=np.clip((form-self.field)/.10+.5,0,1)
        if form>=.999:reveal=np.ones_like(reveal)
        if form<=0:reveal=np.zeros_like(reveal)
        body=self.portrait.copy()
        ghost=.10*math.sin(math.pi*form)
        body.putalpha(Image.fromarray((self.alpha*(reveal+ghost*(1-reveal))*255).astype('uint8')))
        edge=np.maximum(0,1-np.abs(self.field-form)/.045)*self.alpha
        if form in (0,1):edge*=0
        glow=Image.new('RGBA',body.size,(185,171,255,0))
        outline_strength=math.sin(math.pi*form)
        glow.putalpha(Image.fromarray(np.clip(edge*235+self.outline*outline_strength*125,0,255).astype('uint8')))
        composed=Image.alpha_composite(glow.filter(ImageFilter.GaussianBlur(5)),body)
        composed=Image.alpha_composite(composed,glow)
        tx,ty,size=target;tx*=self.scale;ty*=self.scale;size*=self.scale
        full_height=self.portrait.height
        height=max(1,round(full_height+(size-full_height)*shrink))
        composed=composed.resize((max(1,round(composed.width*height/full_height)),height),Image.Resampling.LANCZOS)
        if leaving>.58:
            square=Image.new('RGBA',(height,height));square.alpha_composite(composed,((height-composed.width)//2,0))
            composed=Image.blend(square,self.chibi.resize((height,height),Image.Resampling.LANCZOS),smooth((leaving-.58)/.42))
        cx=w*.5+(tx-w*.5)*shrink
        cy=h*.49+(ty-h*.49)*shrink+math.sin(elapsed*1.4)*2*(1-shrink)
        scene.alpha_composite(composed,(round(cx-composed.width/2),round(cy-composed.height/2)))
        if form>.95 and leaving==0:
            draw=ImageDraw.Draw(scene);draw.text((w/2,h*.955),self.caption,anchor='mm',font=self.font,fill=(214,202,239,255))
        result=scene.convert('RGB')
        if result.size!=self.output:result=result.resize(self.output,Image.Resampling.BILINEAR)
        if form>=.999 and leaving==0:
            high=result.convert('RGBA')
            high.alpha_composite(self.solid,(round(self.output[0]/2-self.solid.width/2),
                round(self.output[1]*.49-self.solid.height/2+math.sin(elapsed*1.4)*2/self.scale)))
            result=high.convert('RGB')
        return result
