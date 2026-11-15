"""Create the MIT geometric default avatar; no external artwork or cloud calls."""
from hashlib import sha256
import json
from pathlib import Path
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
FRAMES = ['idle', 'blink', 'listening', 'thinking', 'speaking', 'wave']


def frame(state):
    image = Image.new('RGBA', (512, 512))
    draw = ImageDraw.Draw(image)
    purple, ink = '#8b72be', '#433958'
    draw.ellipse((44, 44, 468, 468), outline=(139, 114, 190, 70), width=10)
    draw.ellipse((70, 70, 442, 442), fill='#eee8fa', outline=purple, width=12)
    draw.rounded_rectangle((112, 166, 400, 338), radius=60, fill='#fffaff', outline=purple, width=7)
    for x in (194, 318):
        if state == 'blink':
            draw.line((x-18, 238, x+18, 238), fill=ink, width=10)
        else:
            offset = -10 if state == 'thinking' else 0
            draw.ellipse((x-14+offset, 214, x+14+offset, 250), fill=ink)
    if state == 'speaking':
        draw.ellipse((238, 272, 274, 306), fill=purple)
    else:
        draw.arc((226, 262, 286, 300), start=10, end=170, fill=purple, width=7)
    draw.line((256, 72, 256, 32), fill=purple, width=8)
    draw.ellipse((242, 14, 270, 42), fill='#6cbfb4')
    if state == 'listening':
        for box in ((36, 185, 105, 313), (407, 185, 476, 313)):
            draw.arc(box, start=70, end=290, fill='#53a99d', width=8)
    if state == 'wave':
        draw.line((407, 370, 464, 292, 480, 236), fill=purple, width=20)
        draw.ellipse((461, 214, 497, 250), fill='#eee8fa', outline=purple, width=6)
    return image


def main():
    folder = ROOT / 'assets/voice_avatar'
    folder.mkdir(parents=True, exist_ok=True)
    images = [frame(state) for state in FRAMES]
    portrait = Image.new('RGBA', (1024, 1536))
    portrait.paste(images[0].resize((880, 880), Image.Resampling.LANCZOS), (72, 320))
    portrait.save(folder / 'dragon-portrait.png')
    atlas = Image.new('RGBA', (1536, 1024))
    for i, image in enumerate(images):
        atlas.paste(image, ((i % 3)*512, (i // 3)*512))
    atlas.save(folder / 'dragon-chibi-atlas.png')
    images[0].save(folder / 'dragon-chibi.ico', sizes=[(n,n) for n in (16,20,24,32,40,48,64,96,128,256)])
    manifest = {'schema': 1, 'grid': {'columns': 3, 'rows': 2}, 'frames': FRAMES, 'files': {}}
    for name in ('dragon-portrait.png', 'dragon-chibi-atlas.png'):
        raw = (folder / name).read_bytes()
        manifest['files'][name] = {'sha256': sha256(raw).hexdigest(), 'size': len(raw)}
    (folder / 'manifest.json').write_text(json.dumps(manifest, indent=2)+'\n', encoding='utf-8')
    (folder / 'prompts.json').write_text(json.dumps({'generator': 'tools/generate_public_avatar.py',
        'method': 'Original geometric drawing primitives; no model or external image.', 'license': 'MIT'}, indent=2)+'\n', encoding='utf-8')


if __name__ == '__main__':
    main()
